"""Fix my agent: starting a fix, the engine's calls, closing it, and taking a candidate."""

import hashlib
import io
import os
import re
import secrets
import subprocess
import tarfile
import threading
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest
from django.conf import settings as django_settings
from django.db import connection, transaction
from django.test import TestCase
from django.utils import timezone
from django_redis.exceptions import ConnectionInterrupted
from urllib3.exceptions import HTTPError

from integrations.services import github_app
from simulate.models import (
    AgentFixCandidate,
    AgentFixEvalTopUp,
    AgentFixRun,
    AgentVersion,
    CallExecution,
    CodeArchive,
    HarnessAgentVersionRuntime,
    HarnessLockedVersion,
    HarnessLockedVersionMember,
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HarnessTaskSplit,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
)
from simulate.models import (
    TestExecution as SimTestExecution,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.models.harness_versioning import HarnessEnvironmentVersion, TaskSplit
from simulate.models.test_execution import CallTranscript
from simulate.pydantic_schemas.agent_fix import (
    CandidateUpdate,
    CandidateVerdict,
    CheckFailure,
    CheckRunRequest,
    Ending,
    EngineReport,
    EvalGrading,
    EvalReview,
    EvalWarning,
    FailureOwner,
    FixRequest,
    Surface,
    VerdictTier,
)
from simulate.selectors.agent_fix import (
    HELD_BACK_MIN_CASES,
    TRANSCRIPT_CHARS,
    VARIATIONS_LABEL,
    VERDICT_TIERS,
    _record,
    check_failure,
    check_run_parallelism,
    check_run_status,
    committed_usd,
    engine_brief,
    eval_review,
    fix_runs_for_read,
    graded_check_runs,
    held_back_keys,
    is_retryable,
    launch_blocker,
    launch_options,
    limited_validation,
    ran_at,
    split_held_back,
    unlocked_held_back,
    verdict_tiers,
    with_spend,
)
from simulate.services import agent_fix_engine as engine
from simulate.services import (
    agent_fix_github,
    agent_fix_tree,
    agent_fix_tree_counts,
    harness_github,
)
from simulate.services.agent_epoch_constraints import set_epoch_constraints
from simulate.services.agent_fix_runs import (
    close_fix_run,
    continue_fix_run,
    launch_fix_run,
    locked_test_keys,
    make_candidate_default,
    request_stop,
    require_shippable,
    retry_fix_run,
)
from simulate.services.agent_setup import store_agent
from simulate.services.alk_simulate_ingestion import _store_alk_chat_messages
from simulate.services.harness_github import GitHubResponse
from simulate.services.harness_run_evals import queue_evals_for_finished_calls
from simulate.services.harness_versioning.locked_versions import run_locked_version
from simulate.services.harness_versioning.versions import record_authoring
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    clamp_parallelism,
    create_selected_harness_run,
    hash_secret,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import (
    HostedSourceAcquirer,
    _source_object_key,
)
from simulate.services.hosted_harness_ingestion import ingest_result_receipt
from simulate.services.run_traces_v3 import CallUsage
from simulate.tests.harness_validation import settle_validations
from simulate.tests.test_agent_setup_service import source_agent
from simulate.tests.test_code_archives import COMMIT
from simulate.tests.test_code_archives import clones as clones
from simulate.tests.test_harness_affected_scenarios import _proved_on
from simulate.tests.test_harness_agent_versions import _environment, _passing
from simulate.tests.test_harness_amend_archive import NAMES, _key, _read
from simulate.tests.test_harness_environment_regrade import _mapped_eval
from simulate.tests.test_harness_versioning_backfill import (
    _agent_version,
)
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_record import _authoring
from simulate.utils.test_execution_utils import (
    accrue_run_eval_cost,
    eval_source,
    is_fix_check_run,
)
from tfc.constants.api_calls import FIX_CHECK_RUN_EVAL_SOURCE
from tfc.settings import settings as default_settings
from tfc.utils.private_storage import remove_private_object
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.simulation_project import agent_of_run, ensure_simulation_project

pytestmark = pytest.mark.django_db

KEYS = [_key(name) for name in NAMES[:2]]
BASE_AGENT = {"agent.py": b"PROMPT = ''\n"}
AGENT = {"agent.py": b"PROMPT = 'refund first'\n"}
# AGENT's change on BASE_AGENT, as the platform makes it.
PATCH = (
    b"diff --git a/agent.py b/agent.py\nindex fe9af93..3ee06e1 100644\n"
    b"--- a/agent.py\n+++ b/agent.py\n"
    b"@@ -1 +1 @@\n-PROMPT = ''\n+PROMPT = 'refund first'\n"
)
State = AgentFixRun.State
Outcome = AgentFixCandidate.Outcome


@pytest.fixture(autouse=True)
def any_suite_may_launch(settings):
    """These tests run on a two-scenario suite; the floor has its own."""
    settings.AGENT_FIX_MIN_FAILING_CASES = 1


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True


@pytest.fixture(autouse=True)
def temporal():
    """The workflows the services start and cancel, and the usage check, as mocks."""
    runs, fix_engine = (
        "simulate.services.agent_fix_runs",
        "simulate.services.agent_fix_engine",
    )
    with (
        patch(f"{runs}.start_agent_fix_workflow") as start,
        patch(f"{runs}.cancel_agent_fix_workflow") as cancel,
        patch(f"{runs}.signal_agent_fix_ended") as ended,
        patch(f"{runs}.cancel_hosted_harness_gateway_workflow") as cancel_run,
        patch(f"{fix_engine}.start_hosted_harness_gateway_workflow") as start_run,
        patch(f"{fix_engine}.require_harness_call_usage") as usage,
        patch("simulate.services.agent_fix_sandbox.signal_agent_fix_admitted") as admit,
        patch(
            "simulate.services.agent_fix_sweep.signal_agent_fix_admitted"
        ) as sweep_admit,
    ):
        yield SimpleNamespace(
            start=start,
            cancel=cancel,
            ended=ended,
            cancel_run=cancel_run,
            start_run=start_run,
            usage=usage,
            admit=admit,
            sweep_admit=sweep_admit,
        )


@pytest.fixture
def environment(user, workspace, storage):
    """Backfilled to A1/E1/S1: a GitHub agent with two scenarios, proved on that pair
    so a run sends them."""
    from simulate.tests.test_harness_affected_scenarios import _proved_on

    built = _environment(user, workspace, "fix-env", storage)
    _proved_on(built, built.environment_version)
    return built


@pytest.fixture
def source_run(environment):
    """A finished run: the first scenario failed "refunded", the second held everything."""
    run = _run(environment)
    _receipts(
        run,
        {
            KEYS[0]: {"refunded": False, "greeted": True, "apologised": None},
            KEYS[1]: {"refunded": True},
        },
    )
    return run


def _run(
    environment, keys=KEYS, *, key="source", trials=1, state="completed", **kwargs
):
    run, _ = create_selected_harness_run(
        environment,
        scenario_keys=list(keys),
        trials=trials,
        idempotency_key=key,
        **kwargs,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(state=state)
    run.refresh_from_db()
    return run


def _executions(run):
    return HostedHarnessExecution.no_workspace_objects.filter(job=run).select_related(
        "source_scenario", "call_execution"
    )


def _receipts(run, by_key):
    """Give each call of ``run`` a receipt of its scenario's ``{sub_goal: held}``."""
    for execution in _executions(run):
        key = execution.source_scenario.scenario_key
        _receipt(execution.call_execution, key, by_key[key])


def _receipt(call, key, held):
    call.call_metadata = {
        **(call.call_metadata or {}),
        "hosted_harness_receipt": {
            "scenario_key": key,
            "status": "failed" if False in held.values() else "passed",
            "sub_goals": [
                {"name": name, "held": value, "reason": f"{name}?"}
                for name, value in held.items()
            ],
        },
    }
    call.save(update_fields=["call_metadata"])


def _fix_run(
    source_run, *, state=State.RUNNING, budget_usd=5.0, locked_paths=(), **fields
):
    request = FixRequest(
        target_scenario_keys=[KEYS[0]],
        failing_sub_goals=["refunded"],
        surfaces=[Surface.PROMPT],
        locked_paths=list(locked_paths),
        budget_usd=budget_usd,
        max_minutes=30,
    )
    environment = source_run.environment
    fields.setdefault("started_at", timezone.now())
    return AgentFixRun.no_workspace_objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        source_run=source_run,
        base_agent_version_id=source_run.agent_version_id,
        state=state,
        request=request.model_dump(mode="json"),
        **fields,
    )


def _launch(source_run, user, targets=(KEYS[0],), protected=()):
    return launch_fix_run(
        source_run,
        target_scenario_keys=list(targets),
        protected_scenario_keys=list(protected),
        surfaces=[Surface.PROMPT],
        locked_paths=[],
        budget_usd=5.0,
        max_minutes=30,
        user=user,
    )


def _locked_version(run, *, test=(), train=(), unlocked=False, label="2026.11.1"):
    """A locked version of ``run``'s pair whose splits put ``test`` and ``train`` there,
    each a member of the run's suite that grades "refunded", a goal its environment
    version grades."""
    assert run.environment_version_id and run.suite_version_id
    version = HarnessEnvironmentVersion._base_manager.get(id=run.environment_version_id)
    documents = dict(version.documents or {})
    catalogue = list(documents.get("sub_goals") or [])
    if not any(goal.get("name") == "refunded" for goal in catalogue):
        documents["sub_goals"] = [*catalogue, {"name": "refunded"}]
        HarnessEnvironmentVersion._base_manager.filter(id=version.id).update(
            documents=documents
        )
    members = HarnessSuiteMember.no_workspace_objects.filter(
        suite_version_id=run.suite_version_id, scenario_key__in=[*test, *train]
    )
    for member in members:
        member.content = {**(member.content or {}), "sub_goals": [{"name": "refunded"}]}
        member.save(update_fields=["content"])
    now = timezone.now()
    locked_version = HarnessLockedVersion.no_workspace_objects.create(
        environment=run.environment,
        environment_version_id=run.environment_version_id,
        suite_version_id=run.suite_version_id,
        label=label,
        locked_at=now,
        unlocked_at=now if unlocked else None,
        train_count=len(train),
        test_count=len(test),
    )
    for member in members:
        split = TaskSplit.TEST if member.scenario_key in test else TaskSplit.TRAIN
        HarnessTaskSplit.no_workspace_objects.create(
            scenario_id=member.scenario_id,
            split=split,
            first_locked_version=locked_version,
        )
        # The lock's roster, as lock_version writes it.
        HarnessLockedVersionMember.no_workspace_objects.create(
            locked_version=locked_version, scenario_id=member.scenario_id, split=split
        )
    return locked_version


def _both_failing(environment):
    """A finished run on which both scenarios failed "refunded"."""
    run = _run(environment, key="both-failing")
    _receipts(run, dict.fromkeys(KEYS, {"refunded": False}))
    return run


def _measured_by_the_sandbox(source_run, instrumentation="none"):
    """The run's agent as a source agent that names ``instrumentation``: with "none", only
    the sandbox's own measuring saw its model calls, in the agent's hidden project."""
    execution = source_run.test_execution
    version = execution.agent_version or execution.run_test.agent_version
    store_agent(
        agent_version_id=version.id,
        agent=source_agent(instrumentation=instrumentation),
        sdk_version="0.2.3",
    )
    ensure_simulation_project(agent_of_run(execution))


def _tree(files=AGENT, *, links=None):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for path, data in files.items():
            member = tarfile.TarInfo(f"source/{path}")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        for path, target in (links or {}).items():
            member = tarfile.TarInfo(f"source/{path}")
            member.type = tarfile.SYMTYPE
            member.linkname = target
            archive.addfile(member)
    return out.getvalue()


def _candidate(fix_run, attempt=1, *, tree=None, base=BASE_AGENT, base_links=None):
    """A candidate added the engine's way on ``base``, with a preflight that passes."""
    with ExitStack() as stack:
        for one in _passing():
            stack.enter_context(one)
        stack.enter_context(
            patch.object(
                engine, "source_archive", return_value=_tree(base, links=base_links)
            )
        )
        return engine.add_candidate(
            fix_run, attempt=attempt, summary=f"attempt {attempt}", tree=tree or _tree()
        )[0]


@contextmanager
def _legacy_objects(candidate, storage, *, missing_source=False):
    """Re-create the objects left by the old writer, with no digest object to read.

    The environment setup needs in-memory storage. Opt into local MinIO for the
    subsequent reads/writes with AGENT_FIX_TEST_MINIO=1 and a test S3 endpoint.
    """
    from tfc.utils import storage_client

    fix_run = candidate.fix_run
    prefix = f"agent-fix/{fix_run.organization_id}/{fix_run.id}"
    digest_key = candidate.patch_object_key
    source_key = _source_object_key(
        fix_run.organization_id,
        _runtime(candidate.agent_version_id).source["archive_artifact_id"],
    )
    source = storage.objects.pop(source_key)
    checked_patch = storage.objects.pop(digest_key)
    assert checked_patch == PATCH
    candidate.patch_object_key = f"{prefix}/candidate-{candidate.attempt}.patch"
    candidate.save(update_fields=["patch_object_key"])

    with ExitStack() as stack:
        base_key = f"{prefix}/base-source.tar.gz"
        if os.environ.get("AGENT_FIX_TEST_MINIO") == "1":
            from urllib.parse import urlsplit

            assert storage_client.STORAGE_BACKEND == "minio"
            assert urlsplit(os.environ["S3_ENDPOINT"]).hostname in {
                "localhost",
                "127.0.0.1",
                "::1",
            }
            stack.enter_context(patch.object(storage_client, "_client", None))
            client = storage_client.get_storage_client()
            for key in (base_key, source_key, candidate.patch_object_key, digest_key):
                stack.callback(remove_private_object, key, client=client)
        engine._put(base_key, _tree(BASE_AGENT), "application/gzip")
        if not missing_source:
            engine._put(source_key, source, "application/gzip")
        engine._put(candidate.patch_object_key, checked_patch, "text/x-diff")
        # A later writer's valid change on the same base, but not the checked tree.
        other = engine._patch(BASE_AGENT, {"agent.py": b"PROMPT = 'thanks'\n"})
        assert other != PATCH
        engine._put(candidate.patch_object_key, other, "text/x-diff")
        yield


def _applied(directory, files, patch_body):
    """``files`` with ``patch_body`` applied by ``git apply``."""
    directory.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=directory, check=True)
    for path, data in files.items():
        (directory / path).parent.mkdir(parents=True, exist_ok=True)
        (directory / path).write_bytes(data)
    subprocess.run(
        ["git", "apply", "--binary", "-"],
        cwd=directory,
        input=patch_body,
        check=True,
        capture_output=True,
    )
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(directory).parts
    }


def _check(
    fix_run, *, label="base", version_id=None, keys=(KEYS[0],), trials=1, repeat=1
):
    # A check run is dispatched once its transaction commits.
    with TestCase.captureOnCommitCallbacks(execute=True):
        return engine.start_check_run(
            fix_run,
            CheckRunRequest(
                label=label,
                agent_version_id=str(version_id or fix_run.base_agent_version_id),
                scenario_keys=list(keys),
                trials=trials,
                repeat=repeat,
            ),
        )


def _complete_check(*runs, held=None):
    """Mark check runs completed with valid judged receipts on every trial."""
    outcome = held if held is not None else {"refunded": True}
    for run in runs:
        for execution in _executions(run):
            _receipt(
                execution.call_execution,
                execution.source_scenario.scenario_key,
                outcome,
            )
    HostedHarnessJob.no_workspace_objects.filter(
        id__in=[run.id for run in runs]
    ).update(state="completed")


def _degraded(run, *, to, snapshot_digest=None):
    """Finish a check run that really ran at parallelism ``to``."""
    _complete_check(run)
    HostedHarnessAttempt.no_workspace_objects.create(
        job=run,
        attempt_number=1,
        token_hash=hash_secret("a"),
        fence_hash=hash_secret("b"),
        expires_at=timezone.now(),
        effective_parallelism=to,
        snapshot_digest=snapshot_digest,
    )


def _refusal(call, *args, **kwargs):
    with pytest.raises(HostedHarnessError) as caught:
        call(*args, **kwargs)
    return caught.value.code, caught.value.status_code


def _runtime(version_id):
    return HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=version_id
    )


def _move_default_suite(environment, user):
    """Make S2 (the first scenario only) the default, so a run's own suite differs."""
    record_authoring(
        environment, _authoring(names=NAMES[:1]), origin="manual", user=user
    )
    environment.refresh_from_db()


def test_the_floor_leaves_enough_held_back_to_verify_a_fix():
    assert default_settings.AGENT_FIX_MIN_FAILING_CASES == HELD_BACK_MIN_CASES


class TestHeldBackSplit:
    def test_too_few_failing_cases_hold_none_back(self):
        failing = {f"s{i}": ["refunded"] for i in range(11)}

        assert split_held_back("run", failing) == []

    def test_a_third_of_the_failing_cases_are_held_back_the_same_way_each_time(self):
        failing = {f"s{i}": ["refunded"] for i in range(12)}

        held = split_held_back("run", failing)

        assert len(held) == 4
        assert set(held) <= set(failing)
        assert split_held_back("run", failing) == held

    def test_the_last_case_of_a_failing_sub_goal_stays_to_search_on(self):
        # Only s11 fails apologised: holding it back would leave the worker nothing to fix it on.
        failing = {f"s{i}": ["refunded"] for i in range(11)} | {"s11": ["apologised"]}

        for seed in ("a", "b", "c", "d", "e", "f"):
            held = split_held_back(seed, failing)
            assert len(held) == 4
            assert "s11" not in held

    def test_cases_that_passed_are_neither_held_back_nor_counted(self):
        failing = {f"s{i}": ["refunded"] for i in range(11)} | {"clean": []}

        assert split_held_back("run", failing) == []

    # Four failing cases, each with two variations that failed too: twelve cases.
    PARENTS = {f"s{i}-v{n}": f"s{i}" for i in range(4) for n in (1, 2)}

    def test_a_case_and_its_variations_are_held_back_together(self):
        failing = {key: ["refunded"] for key in [f"s{i}" for i in range(4)]}
        failing |= {key: ["refunded"] for key in self.PARENTS}

        for seed in ("a", "b", "c", "d", "e", "f"):
            held = split_held_back(seed, failing, self.PARENTS)
            cases = {self.PARENTS.get(key, key) for key in held}
            # A third is four: one case and its two variations fit, a second would not.
            assert len(cases) == 1
            assert sorted(held) == sorted(
                key for key in failing if self.PARENTS.get(key, key) in cases
            )

    def test_a_case_whose_family_alone_fails_a_sub_goal_stays_to_search_on(self):
        failing = {key: ["refunded"] for key in [f"s{i}" for i in range(1, 4)]}
        failing |= {
            key: ["apologised"] if parent == "s0" else ["refunded"]
            for key, parent in self.PARENTS.items()
        } | {"s0": ["apologised"]}

        for seed in ("a", "b", "c", "d", "e", "f"):
            held = split_held_back(seed, failing, self.PARENTS)
            assert held
            assert "s0" not in {self.PARENTS.get(key, key) for key in held}

    def test_a_tested_case_is_not_left_to_search_on_nor_outside_the_share(self):
        # Off a lock, "tested" (an earlier lock tested it) is always held back. Only it
        # and "untested" fail apologised, so "untested" is the last case left to search
        # on for it; and the tested case takes one of the four a third of 13 holds back.
        failing = {f"s{i}": ["refunded"] for i in range(11)}
        failing |= {"tested": ["apologised"], "untested": ["apologised"]}

        for seed in (str(n) for n in range(50)):
            held = unlocked_held_back(seed, failing, {"tested"})
            assert "tested" in held
            assert "untested" not in held
            assert len(held) == len(failing) // 3

    def test_with_nothing_tested_it_is_the_split_as_before(self):
        failing = {f"s{i}": ["refunded"] for i in range(15)}
        varied = {key: ["refunded"] for key in [f"s{i}" for i in range(4)]}
        varied |= {key: ["refunded"] for key in self.PARENTS}

        for seed in ("a", "b", "c", "d", "e", "f"):
            plain = unlocked_held_back(seed, failing, ())
            with_variations = unlocked_held_back(seed, varied, (), self.PARENTS)
            assert plain == split_held_back(seed, failing)
            assert with_variations == split_held_back(seed, varied, self.PARENTS)


def test_fewer_cases_than_the_verified_minimum_can_never_hold_back_four():
    from itertools import product

    from simulate.pydantic_schemas.agent_fix import (
        VARIATIONS_PER_CASE_MAX,
        variations_per_case_for,
    )
    from simulate.selectors.agent_fix import verified_cases_min

    def most_held_cases(count, *, cap=None):
        """The most distinct cases any split holds back, over every way the count's
        cases can keep their variations, at the default floor of twelve."""
        best = 0
        per_case = cap if cap is not None else variations_per_case_for(count, 12)
        for kept in product(range(per_case + 1), repeat=count):
            failing, parents = {}, {}
            for case, variations in enumerate(kept):
                failing[f"s{case}"] = ["refunded"]
                for number in range(variations):
                    failing[f"s{case}-v{number}"] = ["refunded"]
                    parents[f"s{case}-v{number}"] = f"s{case}"
            if len(failing) < 12:
                continue
            for seed in ("a", "b", "c", "d"):
                held = split_held_back(seed, failing, parents)
                best = max(best, len({parents.get(key, key) for key in held}))
        return best

    assert verified_cases_min() == 6
    assert most_held_cases(5, cap=VARIATIONS_PER_CASE_MAX) < 4
    assert most_held_cases(6) == 4


@pytest.mark.parametrize(
    ("held_back", "parents", "limited"),
    [
        # Four held-back cases from two cases of the run: not enough to verify.
        (["a", "a-v1", "a-v2", "b"], {"a-v1": "a", "a-v2": "a"}, True),
        (["a", "b", "c", "d-v1"], {"d-v1": "d"}, False),
        # Nothing held back: proven on the targets only, not limited validation.
        ([], {}, False),
    ],
)
def test_verified_needs_held_back_cases_from_four_different_cases(
    source_run, held_back, parents, limited
):
    fix_run = _fix_run(source_run)
    fix_run.request = {
        **fix_run.request,
        "held_back_scenario_keys": held_back,
        "variation_parents": parents,
    }

    assert limited_validation(fix_run) is limited


class TestALockedVersion:
    """A run of a locked pair holds back the failing cases of the locked version's test
    split, and none of its test split may be must-pass."""

    def test_its_failing_test_cases_are_held_back_however_few(self, source_run):
        _locked_version(source_run, test=KEYS)

        held = held_back_keys(
            source_run,
            {KEYS[0]: ["refunded"], KEYS[1]: []},
            run_locked_version(source_run),
        )

        # A picked case that passed is no failing case to hold back.
        assert held == [KEYS[0]]

    def test_the_run_s_locked_version_is_the_locked_one_of_its_own_pair(
        self, source_run
    ):
        locked = _locked_version(source_run, test=[KEYS[0]], train=[KEYS[1]])

        found = run_locked_version(source_run)

        assert (found.id, found.label) == (locked.id, "2026.11.1")
        assert found.test_keys == frozenset([KEYS[0]])

    def test_an_epoch_from_a_split_run_holds_back_the_lock_that_run_recorded(
        self, source_run
    ):
        # The run ran under lock A, whose roster holds only KEYS[0], in its test split.
        recorded = _locked_version(source_run, test=[KEYS[0]], label="2026.11.1")
        source_run.locked_version = recorded
        source_run.split = TaskSplit.TEST
        source_run.save(update_fields=["locked_version", "split"])
        # Then the pair was unlocked and relocked as B, whose roster adds KEYS[1] to the
        # test split. KEYS[0] keeps the split A first gave it.
        now = timezone.now()
        HarnessLockedVersion.no_workspace_objects.filter(id=recorded.id).update(
            unlocked_at=now
        )
        relocked = HarnessLockedVersion.no_workspace_objects.create(
            environment=source_run.environment,
            environment_version_id=source_run.environment_version_id,
            suite_version_id=source_run.suite_version_id,
            label="2026.11.2",
            locked_at=now,
            train_count=0,
            test_count=2,
        )
        for key in KEYS:
            member = HarnessSuiteMember.no_workspace_objects.get(
                suite_version_id=source_run.suite_version_id, scenario_key=key
            )
            if key == KEYS[1]:
                HarnessTaskSplit.no_workspace_objects.create(
                    scenario_id=member.scenario_id,
                    split=TaskSplit.TEST,
                    first_locked_version=relocked,
                )
            HarnessLockedVersionMember.no_workspace_objects.create(
                locked_version=relocked,
                scenario_id=member.scenario_id,
                split=TaskSplit.TEST,
            )

        found = run_locked_version(source_run)

        # The run's own lock wins over the pair's current one, though it was unlocked.
        assert (found.id, found.label) == (recorded.id, "2026.11.1")
        assert found.test_keys == frozenset([KEYS[0]])

    def test_an_unlocked_version_is_none_but_its_test_cases_stay_held_back(
        self, source_run
    ):
        _locked_version(source_run, test=[KEYS[0]], train=[KEYS[1]], unlocked=True)

        # An unlocked version is no locked version of the run's...
        assert run_locked_version(source_run) is None
        # ...but a case it tested stays held back, however few cases fail.
        assert held_back_keys(source_run, {KEYS[0]: ["refunded"]}, None) == [KEYS[0]]

    def test_a_member_keeps_the_split_its_lock_gave_it(self, source_run):
        _locked_version(source_run, test=[KEYS[0]], train=[KEYS[1]])
        # A later rule that would no longer score it doesn't move it out of the lock.
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=source_run.suite_version_id, scenario_key=KEYS[0]
        ).update(content={"name": KEYS[0], "sub_goals": []})

        held = held_back_keys(
            source_run, {KEYS[0]: ["refunded"]}, run_locked_version(source_run)
        )

        assert held == [KEYS[0]]

    def test_a_scenario_outside_the_lock_s_roster_has_no_split(self, source_run):
        locked = _locked_version(source_run, test=[KEYS[0]])
        # A split from an earlier lock that this lock's roster doesn't hold.
        member = HarnessSuiteMember.no_workspace_objects.get(
            suite_version_id=source_run.suite_version_id, scenario_key=KEYS[1]
        )
        member.content = {**(member.content or {}), "sub_goals": [{"name": "refunded"}]}
        member.save(update_fields=["content"])
        HarnessTaskSplit.no_workspace_objects.create(
            scenario_id=member.scenario_id,
            split=TaskSplit.TEST,
            first_locked_version=locked,
        )

        found = run_locked_version(source_run)

        assert dict(found.splits) == {KEYS[0]: TaskSplit.TEST}

    def test_a_run_off_any_locked_version_samples_by_environment(self, source_run):
        with patch(
            "simulate.selectors.agent_fix.split_held_back", return_value=["x"]
        ) as split:
            held = held_back_keys(source_run, {KEYS[0]: ["refunded"]}, None)

        assert held == ["x"]
        assert split.call_args.args == (
            str(source_run.environment_id),
            {KEYS[0]: ["refunded"]},
        )

    def test_the_launch_holds_back_the_test_split_below_twelve_cases(
        self, environment, user
    ):
        run = _both_failing(environment)
        locked = _locked_version(run, test=[KEYS[0]], train=[KEYS[1]])

        fix_run = _launch(run, user, targets=KEYS)

        assert fix_run.request["held_back_scenario_keys"] == [KEYS[0]]
        # The launch names the locked version whose test split it held back.
        assert fix_run.request["locked_version_id"] == str(locked.id)
        # The engine reads no evidence of a held-back case.
        brief = engine_brief(fix_run)
        assert {one.scenario_key for one in brief.source_failures} == {KEYS[1]}
        assert limited_validation(fix_run) is True

    def test_a_launch_off_a_locked_version_names_none(self, source_run, user):
        assert _launch(source_run, user).request["locked_version_id"] is None

    def test_a_launch_with_every_failing_case_in_the_test_split_is_refused(
        self, environment, user
    ):
        run = _both_failing(environment)
        _locked_version(run, test=KEYS)

        with pytest.raises(HostedHarnessError) as refused:
            _launch(run, user, targets=KEYS)

        assert (refused.value.code, refused.value.status_code) == (
            "fix_targets_all_test",
            422,
        )
        assert refused.value.details == {"cases": 2}
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_the_refusal_counts_only_the_failing_cases_in_the_test_split(
        self, source_run, user
    ):
        _locked_version(source_run, test=[KEYS[0]], train=[KEYS[1]])

        with pytest.raises(HostedHarnessError) as refused:
            _launch(source_run, user)

        assert refused.value.code == "fix_targets_all_test"
        assert refused.value.details == {"cases": 1}

    def test_a_protected_test_split_case_never_reaches_the_request(
        self, source_run, user
    ):
        _locked_version(source_run, test=[KEYS[1]], train=[KEYS[0]])

        with pytest.raises(HostedHarnessError) as refused:
            _launch(source_run, user, protected=[KEYS[1]])

        assert (refused.value.code, refused.value.status_code) == (
            "fix_protected_in_test",
            422,
        )
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_the_launch_form_names_each_split_and_leaves_the_test_split_unprotected(
        self, source_run
    ):
        _locked_version(source_run, test=[KEYS[1]], train=[KEYS[0]])

        options = launch_options(source_run)

        assert {one.key: one.split for one in options.scenarios} == {
            KEYS[0]: "train",
            KEYS[1]: "test",
        }
        # The second scenario passed, but it is in the test split.
        assert options.suggested.protected_scenario_keys == []
        assert (options.held_back_from, options.locked_version_label) == (
            "locked_version",
            "2026.11.1",
        )

    def test_the_launch_form_holds_back_only_the_test_split(self, environment):
        run = _both_failing(environment)
        _locked_version(run, test=[KEYS[0]], train=[KEYS[1]])

        # A sample would pick the train case; the lock's test split says which.
        with patch(
            "simulate.selectors.agent_fix.split_held_back", return_value=[KEYS[1]]
        ):
            options = launch_options(run)

        # Known now, though the Epoch first writes variations of so few cases.
        assert options.held_back_scenario_keys == [KEYS[0]]

    def test_the_launch_form_off_a_locked_version_samples(self, source_run):
        options = launch_options(source_run)

        assert {one.split for one in options.scenarios} == {None}
        assert options.suggested.protected_scenario_keys == [KEYS[1]]
        assert (options.held_back_from, options.locked_version_label) == (
            "sample",
            None,
        )

    # An earlier lock put a case in test; the run's own pair has no lock now (an edit,
    # rebuild or import moved the default pair, or it was unlocked). A scenario keeps
    # the split it got at its first lock, and the next lock tests it again.

    def test_a_case_an_earlier_lock_tested_cannot_be_must_pass(self, source_run, user):
        _locked_version(source_run, test=[KEYS[1]], train=[KEYS[0]], unlocked=True)

        with pytest.raises(HostedHarnessError) as refused:
            _launch(source_run, user, protected=[KEYS[1]])

        assert (refused.value.code, refused.value.status_code) == (
            "fix_protected_in_test",
            422,
        )
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_a_failing_case_an_earlier_lock_tested_is_held_back(
        self, environment, user
    ):
        run = _both_failing(environment)
        _locked_version(run, test=[KEYS[0]], train=[KEYS[1]], unlocked=True)

        fix_run = _launch(run, user, targets=KEYS)

        # Held back however few cases there are; no locked version is named.
        assert fix_run.request["held_back_scenario_keys"] == [KEYS[0]]
        assert fix_run.request["locked_version_id"] is None
        brief = engine_brief(fix_run)
        assert {one.scenario_key for one in brief.source_failures} == {KEYS[1]}

    def test_every_failing_case_an_earlier_lock_tested_is_refused(
        self, environment, user
    ):
        run = _both_failing(environment)
        _locked_version(run, test=KEYS, unlocked=True)

        with pytest.raises(HostedHarnessError) as refused:
            _launch(run, user, targets=KEYS)

        assert refused.value.code == "fix_targets_all_test"
        assert refused.value.details == {"cases": 2}

    def test_the_launch_form_reads_a_case_an_earlier_lock_tested_as_test(
        self, source_run
    ):
        _locked_version(source_run, test=[KEYS[1]], train=[KEYS[0]], unlocked=True)

        options = launch_options(source_run)

        assert {one.key: one.split for one in options.scenarios} == {
            KEYS[0]: None,
            KEYS[1]: "test",
        }
        # The second scenario passed, but a later lock tests it.
        assert options.suggested.protected_scenario_keys == []
        assert (options.held_back_from, options.locked_version_label) == (
            "sample",
            None,
        )

    def test_an_issue_epoch_never_protects_a_case_an_earlier_lock_tested(
        self, source_run
    ):
        _locked_version(source_run, test=[KEYS[1]], train=[KEYS[0]], unlocked=True)

        assert locked_test_keys(source_run) == frozenset({KEYS[1]})


def _open_suite_draft(environment):
    """Unsaved scenario changes on the environment's default suite."""
    return HarnessSuiteVersion.no_workspace_objects.create(
        job=environment,
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        status="draft",
        origin="manual",
        hash="sha256:" + "d" * 64,
        archive_object_key="drafts/suite.tar.gz",
        archive_sha256="0" * 64,
        archive_size=1,
        parent=environment.suite_version,
    )


class TestLaunch:
    def test_too_few_failing_cases_are_refused_and_passing_ones_do_not_count(
        self, source_run, user, settings
    ):
        # One failing case and its three variations cannot reach five.
        settings.AGENT_FIX_MIN_FAILING_CASES = 5

        with pytest.raises(HostedHarnessError) as refused:
            _launch(source_run, user, targets=KEYS)

        assert refused.value.code == "fix_targets_too_few"
        assert refused.value.status_code == 422
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_a_run_under_the_floor_writes_variations_first_instead_of_refusing(
        self, source_run, user, settings
    ):
        # One failing case and its three variations can reach four.
        settings.AGENT_FIX_MIN_FAILING_CASES = 4

        fix_run = _launch(source_run, user)

        request = FixRequest.model_validate(fix_run.request)
        assert (
            request.variations_pending,
            request.target_scenario_keys,
            request.held_back_scenario_keys,
            fix_run.suite_version_id,
        ) == (True, [KEYS[0]], [], None)

    def test_an_open_suite_draft_refuses_a_fix_that_writes_variations(
        self, environment, source_run, user, settings
    ):
        settings.AGENT_FIX_MIN_FAILING_CASES = 4
        _open_suite_draft(environment)

        refused = _refusal(_launch, source_run, user)
        options = launch_options(source_run)

        assert refused == ("fix_draft_open", 409)
        assert not AgentFixRun.no_workspace_objects.exists()
        # The fix itself could start: only the variations it writes first are blocked.
        assert options.blocked is None
        assert options.variations_blocked.code == "fix_draft_open"
        # A fix with enough failing cases writes no variations, so the draft is no matter.
        settings.AGENT_FIX_MIN_FAILING_CASES = 1
        fix_run = _launch(source_run, user)
        assert FixRequest.model_validate(fix_run.request).variations_pending is False

    def test_variations_that_would_not_fit_are_refused(
        self, source_run, user, settings
    ):
        settings.AGENT_FIX_MIN_FAILING_CASES = 4

        # The suite's two scenarios and three variations.
        with patch("simulate.services.agent_fix_runs.CHAT_CHECKPOINT_MAX_SCENARIOS", 4):
            too_many = _refusal(_launch, source_run, user)
        # The failing case and its three variations, once each.
        settings.HARNESS_MAX_EXECUTIONS_PER_RUN = 3
        too_large = _refusal(_launch, source_run, user)

        assert (too_many, too_large) == (
            ("scenario_limit_exceeded", 422),
            ("run_too_large", 422),
        )
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_the_split_reaches_the_request_and_the_engine(self, source_run, user):
        with patch(
            "simulate.selectors.agent_fix.split_held_back", return_value=[KEYS[0]]
        ) as split:
            fix_run = _launch(source_run, user)

        assert split.call_args.args == (
            str(source_run.environment_id),
            {KEYS[0]: ["refunded"]},
        )
        assert fix_run.request["held_back_scenario_keys"] == [KEYS[0]]
        assert engine_brief(fix_run).request.held_back_scenario_keys == [KEYS[0]]

    def test_proves_the_fix_on_the_targets_failed_sub_goals_and_starts_on_commit(
        self, source_run, user, temporal, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            fix_run = _launch(source_run, user)
            temporal.start.assert_not_called()

        temporal.start.assert_called_once_with(str(fix_run.id))
        assert (fix_run.state, fix_run.base_agent_version_id) == (
            State.QUEUED,
            source_run.agent_version_id,
        )
        # A sub-goal that held or was left undecided is not one to fix.
        assert fix_run.request["failing_sub_goals"] == ["refunded"]

    def test_a_workflow_that_cannot_start_ends_the_fix_and_frees_the_environment(
        self, source_run, user, temporal, django_capture_on_commit_callbacks
    ):
        temporal.start.side_effect = RuntimeError("temporal is down")
        with django_capture_on_commit_callbacks(execute=True):
            _launch(source_run, user)
        failed = AgentFixRun.no_workspace_objects.get()

        temporal.start.side_effect = None
        with django_capture_on_commit_callbacks(execute=True):
            again = _launch(source_run, user)

        assert (failed.state, failed.failure["code"]) == (
            State.FAILED,
            "fix_dispatch_failed",
        )
        assert again.state == State.QUEUED

    def test_launches_from_a_run_where_the_agent_broke_the_conversation(
        self, environment, user
    ):
        run = _run(environment)
        for execution in _executions(run):
            call = execution.call_execution
            call.call_metadata = {
                **(call.call_metadata or {}),
                "hosted_harness_receipt": {
                    "status": "errored",
                    "failure": {"domain": "agent", "code": "target_agent_failed"},
                    "sub_goals": [{"name": "refunded", "held": None}],
                },
            }
            call.save(update_fields=["call_metadata"])

        assert _launch(run, user).request["failing_sub_goals"] == ["refunded"]

    def test_refuses_an_environment_as_the_source(self, environment, user):
        assert _refusal(_launch, environment, user) == ("fix_source_not_a_run", 422)

    @pytest.mark.parametrize(
        "flag", ["HARNESS_VERSIONING_ENABLED", "HARNESS_BUNDLE_CERTIFY_ENABLED"]
    )
    def test_refuses_without_versions_or_builds(self, source_run, user, settings, flag):
        setattr(settings, flag, False)

        assert _refusal(_launch, source_run, user) == ("fix_unavailable", 422)
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_refuses_a_run_that_has_not_finished(self, source_run, user):
        HostedHarnessJob.no_workspace_objects.filter(id=source_run.id).update(
            state=HostedHarnessJob.State.RUNNING
        )
        source_run.refresh_from_db()

        assert _refusal(_launch, source_run, user) == ("fix_source_running", 409)

    @pytest.mark.parametrize("kind", ["provider", "phone", "livekit"])
    def test_refuses_an_agent_whose_source_runs_elsewhere(self, source_run, user, kind):
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=source_run.agent_version_id
        ).update(source_kind=kind)

        assert _refusal(_launch, source_run, user) == ("fix_agent_not_editable", 422)

    def test_refuses_scenarios_the_run_did_not_play(self, source_run, user):
        with pytest.raises(HostedHarnessError) as caught:
            _launch(source_run, user, targets=[KEYS[0], "never-played"])

        assert (caught.value.code, caught.value.status_code) == (
            "fix_targets_unknown",
            400,
        )
        assert "never-played" in caught.value.message

    def test_refuses_scenarios_that_passed(self, source_run, user):
        assert _refusal(_launch, source_run, user, targets=[KEYS[1]]) == (
            "fix_targets_passed",
            422,
        )

    def test_one_fix_at_a_time_per_environment(
        self, source_run, user, temporal, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            first = _launch(source_run, user)
            refused = _refusal(_launch, source_run, user)

        assert refused == ("fix_run_active", 409)
        temporal.start.assert_called_once_with(str(first.id))

        close_fix_run(first.id, State.READY)
        again = _launch(source_run, user)

        assert again.id != first.id


def _pin_github(source_run, **access):
    """Make ``source_run`` a run of a public GitHub repository at a commit of its own,
    recorded as the gateway records it, or reached as ``access`` says. Its listing's
    counts are kept per commit."""
    commit = access.pop("commit_sha", None) or secrets.token_hex(20)
    payload = {
        **source_run.payload,
        "source": {
            "kind": "github",
            "repository": "acme/agent",
            "ref": "main",
            "visibility": "public",
            "commit_sha": commit,
            **access,
        },
    }
    HostedHarnessJob.no_workspace_objects.filter(id=source_run.id).update(
        payload=payload
    )
    source_run.refresh_from_db()
    return commit


def _listing(
    files,
    *,
    size=1,
    links=0,
    submodules=0,
    folders=0,
    truncated=False,
    attributes=b"",
):
    """GitHub's recursive listing of a commit's tree, before checkout filters."""
    tree = [
        {"path": f"f{n}.py", "mode": "100644", "type": "blob", "size": size}
        for n in range(files)
    ]
    if attributes:
        tree.append(
            {
                "path": ".gitattributes",
                "mode": "100644",
                "type": "blob",
                "size": len(attributes),
            }
        )
    tree += [
        {"path": f"link{n}", "mode": "120000", "type": "blob", "size": 9}
        for n in range(links)
    ]
    tree += [
        {"path": f"sub{n}", "mode": "160000", "type": "commit"}
        for n in range(submodules)
    ]
    tree += [
        {"path": f"dir{n}", "mode": "040000", "type": "tree"} for n in range(folders)
    ]
    return GitHubResponse("ok", {"tree": tree, "truncated": truncated})


@contextmanager
def _github_lists(reply, *, stored=None):
    """GitHub answering every listing with ``reply``, the archive the platform stored
    for the commit being ``stored``, and the agent's code never fetched."""
    row = SimpleNamespace(object_key=str(uuid.uuid4())) if stored is not None else None
    with (
        patch.object(
            agent_fix_tree, "commit_archive_record", return_value=row
        ) as record,
        patch.object(agent_fix_tree, "take_workspace_read"),
        patch.object(agent_fix_tree, "github_get", return_value=reply) as listing,
        patch.object(
            agent_fix_tree, "read_commit_archive", return_value=stored
        ) as archive,
        patch.object(
            engine, "run_source_archive", side_effect=AssertionError("fetched code")
        ),
    ):
        yield SimpleNamespace(listing=listing, record=record, archive=archive)


class TestLaunchTreeLimits:
    """A GitHub agent's repository over the limits candidate processing enforces is
    refused at launch, before any run of the base version is billed."""

    @pytest.mark.parametrize(
        ("setting", "limit", "listed"),
        [
            ("AGENT_FIX_MAX_TREE_FILES", 5, {"files": 6}),
            # Ten entries listed fit the cap of ten: the archive's own source/
            # folder takes it over.
            ("AGENT_FIX_MAX_TREE_FILES", 5, {"files": 1, "folders": 9}),
        ],
        ids=["files", "entries"],
    )
    def test_a_repository_over_a_limit_is_refused_before_any_fix_exists(
        self, source_run, user, settings, setting, limit, listed
    ):
        setattr(settings, setting, limit)
        _pin_github(source_run)

        with _github_lists(_listing(**listed)) as github:
            options = launch_options(source_run)
            refused = _refusal(_launch, source_run, user)

        assert options.blocked.code == "fix_tree_too_large"
        assert refused == ("fix_tree_too_large", 413)
        assert not AgentFixRun.no_workspace_objects.exists()
        assert not HostedHarnessJob.no_workspace_objects.filter(
            fix_run__isnull=False
        ).exists()
        # The listing of the run's commit decided: no archive was read.
        github.archive.assert_not_called()
        path = github.listing.call_args.args[0]
        assert path.startswith("/repos/acme/agent/git/trees/")
        assert path.endswith("?recursive=1")

    def test_links_and_submodules_are_no_files_so_a_tree_that_fits_launches(
        self, source_run, user, settings
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 5
        _pin_github(source_run)

        with _github_lists(_listing(5, links=2, submodules=1)) as github:
            options = launch_options(source_run)
            fix_run = _launch(source_run, user)

        assert options.blocked is None
        assert fix_run.state == State.QUEUED
        github.archive.assert_not_called()

    def test_linked_tree_at_the_byte_cap_launches_and_accepts_a_same_size_edit(
        self, source_run, user, settings
    ):
        base = {"agent.py": b"answer = 1\n"}
        edited = {"agent.py": b"answer = 2\n"}
        links = {"alias.py": "agent.py"}
        settings.AGENT_FIX_MAX_TREE_BYTES = len(base["agent.py"])
        _pin_github(source_run)
        with _github_lists(
            _listing(1, size=len(base["agent.py"]), links=1),
            stored=_tree(base, links=links),
        ) as github:
            fix_run = _launch(source_run, user)

        github.archive.assert_called_once()
        assert fix_run.state == State.QUEUED
        fix_run.state = State.RUNNING
        fix_run.save(update_fields=["state"])
        candidate = _candidate(fix_run, tree=_tree(edited), base=base, base_links=links)
        assert engine._checked_tree(candidate) == engine.ArchiveTree(edited, links)

    def test_a_tree_at_the_entry_cap_with_its_source_folder_launches(
        self, source_run, user, settings
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 5
        _pin_github(source_run)

        # Nine entries listed and the archive's source/ folder: the cap of ten.
        with _github_lists(_listing(1, folders=8)) as github:
            options = launch_options(source_run)
            fix_run = _launch(source_run, user)

        assert options.blocked is None
        assert fix_run.state == State.QUEUED
        github.archive.assert_not_called()

    def test_measured_checkout_bytes_block_the_form_and_launch_without_io(
        self, source_run, user, settings
    ):
        settings.AGENT_FIX_MAX_TREE_BYTES = 100
        _pin_github(source_run)
        with _github_lists(_listing(1), stored=_tree()) as github:
            key = agent_fix_tree_counts.archive_size_key(
                github.record.return_value.object_key
            )
            agent_fix_tree_counts.keep_size(
                key, agent_fix_tree_counts.TreeSize(1, 101, 2, complete=True)
            )
            assert launch_options(source_run).blocked.code == "fix_tree_too_large"
            assert _refusal(_launch, source_run, user) == ("fix_tree_too_large", 413)

        github.listing.assert_not_called()
        github.archive.assert_not_called()
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_failed_upload_keeps_the_byte_limit_for_the_measured_checkout(
        self, source_run, user, settings, storage, clones
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 5
        settings.AGENT_FIX_MAX_TREE_BYTES = 8
        _pin_github(source_run, commit_sha=COMMIT)
        with patch.object(storage, "put_object", side_effect=HTTPError()) as put:
            _, commit = HostedSourceAcquirer().acquire(source_run)

        assert commit == COMMIT
        assert len(clones) == 1
        put.assert_called_once()
        assert not CodeArchive.no_workspace_objects.filter(
            organization_id=source_run.organization_id,
            workspace_id=source_run.workspace_id,
            repository=source_run.payload["source"]["repository"],
            commit_sha=commit,
        ).exists()
        with (
            patch.object(agent_fix_tree, "take_workspace_read"),
            patch.object(agent_fix_tree, "github_get", return_value=_listing(1)),
        ):
            assert _refusal(_launch, source_run, user) == ("fix_tree_too_large", 413)

        assert not AgentFixRun.no_workspace_objects.exists()

    def test_listed_bytes_that_fit_are_no_proof_when_checkout_can_change_them(
        self, source_run, user, settings
    ):
        settings.AGENT_FIX_MAX_TREE_BYTES = 100
        commit = _pin_github(source_run)
        attributes = b"*.py text eol=crlf\n"
        blob = b"x\n" * 32
        checkout = blob.replace(b"\n", b"\r\n")
        limit = settings.AGENT_FIX_MAX_TREE_BYTES
        assert len(blob) + len(attributes) <= limit < len(checkout) + len(attributes)
        listed = _listing(1, size=len(blob), attributes=attributes)
        over = _tree({"f0.py": checkout, ".gitattributes": attributes})

        with _github_lists(listed, stored=over) as github:
            options = launch_options(source_run)
            read_by_the_form = github.archive.call_count
            refused = _refusal(_launch, source_run, user)

        assert (options.blocked, read_by_the_form) == (None, 0)
        assert refused == ("fix_tree_too_large", 413)
        assert github.record.call_args.kwargs["commit_sha"] == commit
        github.archive.assert_called_once_with(github.record.return_value)
        assert not AgentFixRun.no_workspace_objects.exists()
        assert not HostedHarnessJob.no_workspace_objects.filter(
            fix_run__isnull=False
        ).exists()

    def test_an_over_limit_byte_total_that_checkout_can_change_leaves_the_form_open(
        self, source_run, user, settings
    ):
        settings.AGENT_FIX_MAX_TREE_BYTES = 100
        _pin_github(source_run)
        attributes = b"*.py text working-tree-encoding=ISO-8859-1\n"
        text = "é" * 40
        blob, checkout = text.encode("utf-8"), text.encode("latin-1")
        limit = settings.AGENT_FIX_MAX_TREE_BYTES
        assert len(checkout) + len(attributes) <= limit < len(blob) + len(attributes)
        listed = _listing(1, size=len(blob), attributes=attributes)
        fits = _tree({"f0.py": checkout, ".gitattributes": attributes})

        with _github_lists(listed, stored=fits) as github:
            options = launch_options(source_run)
            read_by_the_form = github.archive.call_count
            fix_run = _launch(source_run, user)

        assert (options.blocked, read_by_the_form) == (None, 0)
        assert fix_run.state == State.QUEUED
        github.archive.assert_called_once()

    def test_an_unread_listing_leaves_the_form_open_and_the_launch_reads_the_archive(
        self, source_run, user, settings
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 5
        commit = _pin_github(source_run)
        over = _tree({f"f{n}.py": b"x" for n in range(6)})

        with _github_lists(GitHubResponse("rate_limited"), stored=over) as github:
            options = launch_options(source_run)
            read_by_the_form = github.archive.call_count
            refused = _refusal(_launch, source_run, user)

        assert (options.blocked, read_by_the_form) == (None, 0)
        assert refused == ("fix_tree_too_large", 413)
        assert github.record.call_args.kwargs["commit_sha"] == commit
        github.archive.assert_called_once_with(github.record.return_value)
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_a_partial_listing_that_fits_so_far_is_no_proof_the_tree_fits(
        self, source_run, user, settings
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 5
        _pin_github(source_run)
        over = _tree({f"f{n}.py": b"x" for n in range(6)})

        with _github_lists(_listing(3, truncated=True), stored=over):
            options = launch_options(source_run)
            refused = _refusal(_launch, source_run, user)

        assert options.blocked is None
        assert refused == ("fix_tree_too_large", 413)

    @pytest.mark.parametrize(
        ("state", "launch", "options"),
        [
            (State.FAILED, retry_fix_run, {}),
            (State.OUT_OF_BUDGET, continue_fix_run, {"budget_credits": 15}),
        ],
        ids=["retry", "continue"],
    )
    def test_an_oversized_archive_refuses_the_next_epoch(
        self, source_run, user, settings, state, launch, options
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 1
        commit = _pin_github(source_run)
        original = _fix_run(source_run, state=state)
        over = _tree({"one.py": b"1", "two.py": b"2"})

        # One failed listing; the archive still prevents another epoch.
        with _github_lists(GitHubResponse("error"), stored=over) as github:
            refused = _refusal(launch, original, user=user, **options)

        assert refused == ("fix_tree_too_large", 413)
        github.archive.assert_called_once_with(github.record.return_value)
        github.listing.assert_called_once()
        github.record.assert_called_once_with(
            organization_id=source_run.organization_id,
            workspace_id=source_run.workspace_id,
            repository="acme/agent",
            commit_sha=commit,
        )
        assert AgentFixRun.no_workspace_objects.get().id == original.id

    def test_without_the_listing_or_a_stored_archive_the_launch_goes_ahead(
        self, source_run, user, settings
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 5
        _pin_github(source_run)

        with _github_lists(GitHubResponse("error")) as github:
            fix_run = _launch(source_run, user)

        # Candidate processing still refuses a tree over the limits.
        assert fix_run.state == State.QUEUED
        github.record.assert_called_once()
        github.listing.assert_called_once()
        github.archive.assert_not_called()

    def test_a_run_without_a_github_commit_never_asks_github(self, source_run, user):
        with _github_lists(GitHubResponse("error")) as github:
            options = launch_options(source_run)
            fix_run = _launch(source_run, user)

        assert (options.blocked, fix_run.state) == (None, State.QUEUED)
        github.listing.assert_not_called()
        github.archive.assert_not_called()

    def test_public_run_without_a_workspace_can_launch(self, source_run, user):
        HostedHarnessJob.no_workspace_objects.filter(
            id__in=[source_run.id, source_run.environment_id]
        ).update(workspace_id=None)
        commit = _pin_github(source_run)

        with _github_lists(_listing(1), stored=_tree()) as github:
            options = launch_options(source_run)
            fix_run = _launch(source_run, user)

        assert options.blocked is None
        assert fix_run.state == State.QUEUED
        # No workspace budget or installation is borrowed. Both paths look up the
        # checkout in the original scope; only the launch needs its bytes.
        github.listing.assert_not_called()
        assert github.record.call_count == 2
        for lookup in github.record.call_args_list:
            assert lookup.kwargs == {
                "organization_id": source_run.organization_id,
                "workspace_id": None,
                "repository": "acme/agent",
                "commit_sha": commit,
            }
        github.archive.assert_called_once_with(github.record.return_value)

    def test_a_private_repository_whose_installation_left_is_never_read(
        self, source_run, user, settings, temporal, django_capture_on_commit_callbacks
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 1
        _pin_github(source_run, visibility="private", installation_id="77")
        over = _tree({"one.py": b"1", "two.py": b"2"})
        kept = MagicMock()

        with (
            _github_lists(_listing(2), stored=over) as github,
            patch.object(agent_fix_tree_counts, "cache", kept),
            patch(
                "integrations.services.github_app.installation_connected",
                return_value=False,
            ) as connected,
            django_capture_on_commit_callbacks(execute=True),
        ):
            blocked = agent_fix_tree.tree_blocker(source_run)
            check = agent_fix_tree.check_tree(agent_fix_tree.run_tree(source_run))
            refused = _refusal(_launch, source_run, user)

        assert refused == ("github_installation_not_connected", 422)
        assert not AgentFixRun.no_workspace_objects.exists()
        temporal.start.assert_not_called()
        assert blocked.code == "github_installation_not_connected"
        assert check.denied
        github.record.assert_not_called()
        connected.assert_called_with(
            organization_id=source_run.organization_id,
            workspace_id=source_run.workspace_id,
            installation_id="77",
        )
        # Neither the counts kept, GitHub nor the stored archive is read.
        kept.get.assert_not_called()
        github.listing.assert_not_called()
        github.archive.assert_not_called()

    def test_removing_one_repository_revokes_its_stored_tree(self, source_run, user):
        installation = str(uuid.uuid4().int)
        _pin_github(source_run, visibility="private", installation_id=installation)
        repo = {"id": 1, "full_name": "acme/agent", "private": True}
        other = {"id": 2, "full_name": "acme/agent-tools", "private": True}
        with (
            patch.object(github_app, "installation_connected", return_value=True),
            patch.object(
                github_app, "installation_credential", return_value=nullcontext("token")
            ),
            patch.object(github_app, "_paged", side_effect=[[repo, other], [other]]),
            _github_lists(_listing(1), stored=_tree()) as github,
        ):
            key = agent_fix_tree_counts.archive_size_key(
                github.record.return_value.object_key
            )
            agent_fix_tree_counts.keep_size(
                key, agent_fix_tree_counts.TreeSize(1, 1, 2, complete=True)
            )
            assert launch_options(source_run).blocked is None
            # The repository-selection webhook invalidates grants, not the connection
            # or the archive's cached measurements.
            github_app.forget_repositories(installation)
            with patch.object(agent_fix_tree, "kept_size") as counts:
                blocked = launch_options(source_run).blocked
                assert blocked.code == "github_repository_not_found"
                assert _refusal(_launch, source_run, user) == (
                    "github_repository_not_found",
                    422,
                )

        counts.assert_not_called()
        github.record.assert_called_once()
        github.listing.assert_not_called()
        github.archive.assert_not_called()
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_a_private_repository_is_listed_with_its_own_installation_only(
        self, source_run, settings
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 1
        _pin_github(source_run, visibility="private", installation_id="77")
        provider = MagicMock()
        provider.from_settings.return_value.credential.return_value = nullcontext(
            "installation-token"
        )

        with (
            _github_lists(_listing(2)) as github,
            patch.object(agent_fix_tree, "GitHubAppTokenProvider", provider),
            patch.object(github_app, "installation_connected", return_value=True),
            patch(
                "simulate.services.agent_connect.installation_repository_id",
                return_value=1,
            ),
        ):
            blocked = agent_fix_tree.tree_blocker(source_run)

        assert blocked.code == "fix_tree_too_large"
        provider.from_settings.return_value.credential.assert_called_once_with("77")
        credential = github.listing.call_args.kwargs["credential"]
        assert (credential.token, credential.installation_id) == (
            "installation-token",
            "77",
        )

    def test_private_counts_are_not_reused_across_workspaces_or_installations(
        self, source_run
    ):
        _pin_github(source_run, visibility="private", installation_id="77")
        tree = agent_fix_tree.run_tree(source_run)
        provider = MagicMock()
        provider.credential.side_effect = lambda _: nullcontext("installation-token")
        with (
            _github_lists(_listing(2)) as github,
            patch.object(
                agent_fix_tree.GitHubAppTokenProvider,
                "from_settings",
                return_value=provider,
            ),
            patch.object(github_app, "installation_connected", return_value=True),
            patch(
                "simulate.services.agent_connect.installation_repository_id",
                return_value=1,
            ),
        ):
            first = agent_fix_tree.listed_tree_size(tree)
            assert agent_fix_tree.listed_tree_size(tree) == first
            assert github.listing.call_count == 1
            for other in (
                replace(tree, workspace_id=uuid.uuid4()),
                replace(tree, installation_id="88"),
            ):
                assert agent_fix_tree.listed_tree_size(other) == first

        assert github.listing.call_count == 3

    def test_an_unreachable_cache_still_lets_the_archive_decide(
        self, source_run, user, settings
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 5
        _pin_github(source_run)
        over = _tree({f"f{n}.py": b"x" for n in range(6)})
        down = MagicMock()
        down.get.side_effect = ConnectionInterrupted(connection=None)

        with (
            _github_lists(_listing(3, truncated=True), stored=over) as github,
            patch.object(agent_fix_tree_counts, "cache", down),
        ):
            options = launch_options(source_run)
            refused = _refusal(_launch, source_run, user)

        assert options.blocked is None
        assert refused == ("fix_tree_too_large", 413)
        github.archive.assert_called_once()

    def test_a_listing_that_cannot_be_kept_still_decides(
        self, source_run, user, settings
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 5
        _pin_github(source_run)
        down = MagicMock()
        down.get.return_value = None
        down.set.side_effect = ConnectionInterrupted(connection=None)

        with (
            _github_lists(_listing(6)) as github,
            patch.object(agent_fix_tree_counts, "cache", down),
        ):
            options = launch_options(source_run)
            refused = _refusal(_launch, source_run, user)

        assert options.blocked.code == "fix_tree_too_large"
        assert refused == ("fix_tree_too_large", 413)
        down.set.assert_called()
        github.archive.assert_not_called()

    def test_a_failed_quota_write_does_not_discard_the_listing(
        self, source_run, user, settings
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 5
        _pin_github(source_run)
        response = MagicMock(status_code=200, headers={"X-RateLimit-Remaining": "17"})
        response.json.return_value = _listing(6).body

        with (
            patch.object(harness_github.requests, "get", return_value=response) as get,
            patch.object(harness_github, "cache", wraps=harness_github.cache) as cache,
        ):
            cache.set.side_effect = ConnectionInterrupted(connection=None)
            refused = _refusal(_launch, source_run, user)

        assert cache.incr.call_count == 3
        get.assert_called_once()
        cache.set.assert_called_once_with("harness:gh-remaining:None", 17, 3600)
        assert refused == ("fix_tree_too_large", 413)
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_with_no_workspace_reads_left_github_is_not_asked(
        self, source_run, user, settings
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 5
        _pin_github(source_run)
        over = _tree({f"f{n}.py": b"x" for n in range(6)})
        spent = HostedHarnessError(
            "github_workspace_limit", "No reads left", status_code=429
        )

        with (
            _github_lists(_listing(6), stored=over) as github,
            patch.object(
                agent_fix_tree, "take_workspace_read", side_effect=spent
            ) as take,
        ):
            options = launch_options(source_run)
            refused = _refusal(_launch, source_run, user)

        assert options.blocked is None
        assert refused == ("fix_tree_too_large", 413)
        take.assert_called_with(
            source_run.workspace_id, organization_id=source_run.organization_id
        )
        github.listing.assert_not_called()
        github.archive.assert_called_once()

    def test_a_kept_listing_takes_no_workspace_read(self, source_run, settings):
        settings.AGENT_FIX_MAX_TREE_FILES = 5
        _pin_github(source_run)

        with (
            _github_lists(_listing(6)) as github,
            patch.object(agent_fix_tree, "take_workspace_read") as take,
        ):
            first = launch_options(source_run)
            again = launch_options(source_run)

        assert first.blocked.code == again.blocked.code == "fix_tree_too_large"
        assert (take.call_count, github.listing.call_count) == (1, 1)


class TestRetry:
    def test_a_failed_fix_starts_again_once_with_its_request(
        self, source_run, user, temporal, django_capture_on_commit_callbacks
    ):
        # Our own outage can end a fix on its deadline; that is retried like any failure.
        failed = _fix_run(
            source_run,
            state=State.FAILED,
            failure={"code": "fix_deadline", "message": "m"},
        )

        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(failed, user=user)

        temporal.start.assert_called_once_with(str(retried.id))
        assert (
            retried.state,
            retried.retried_from_id,
            retried.request,
            retried.base_agent_version_id,
        ) == (State.QUEUED, failed.id, failed.request, failed.base_agent_version_id)
        assert not is_retryable(failed)
        assert _refusal(retry_fix_run, failed, user=user) == ("fix_not_retryable", 409)

    def test_a_retry_that_fails_is_not_retried_again(
        self, source_run, user, temporal, django_capture_on_commit_callbacks
    ):
        # Once is per epoch, not per row: each retry would spend again.
        failed = _fix_run(
            source_run,
            state=State.FAILED,
            failure={"code": "fix_deadline", "message": "m"},
        )
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(failed, user=user)
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.FAILED,
            started_at=timezone.now(),
            failure={"code": "fix_deadline", "message": "m"},
        )
        retried.refresh_from_db()

        assert (is_retryable(retried), is_retryable(failed)) == (False, False)
        with pytest.raises(HostedHarnessError) as caught:
            retry_fix_run(retried, user=user)
        assert (caught.value.code, caught.value.status_code, caught.value.message) == (
            "fix_not_retryable",
            409,
            "This epoch was the retry. Run a new epoch from the run's Debug failures.",
        )
        assert failed.retries.count() == 1

    @pytest.mark.parametrize("from_the_retry", [False, True])
    @pytest.mark.parametrize("code", ["fix_dispatch_failed", "fix_queue_timeout"])
    def test_a_retry_that_never_started_leaves_the_one_retry(
        self,
        source_run,
        user,
        temporal,
        django_capture_on_commit_callbacks,
        code,
        from_the_retry,
    ):
        # It could not be scheduled, or waited too long for a slot: it spent nothing.
        failed = _fix_run(
            source_run,
            state=State.FAILED,
            failure={"code": "fix_engine_died", "message": "m"},
        )
        unstarted = _fix_run(
            source_run,
            state=State.FAILED,
            retried_from=failed,
            started_at=None,
            failure={"code": code, "message": "m"},
        )

        assert (is_retryable(failed), is_retryable(unstarted)) == (True, True)
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(unstarted if from_the_retry else failed, user=user)

        # Either Retry starts the failed epoch again, so its check runs are reused.
        assert (retried.state, retried.retried_from_id) == (State.QUEUED, failed.id)
        temporal.start.assert_called_once_with(str(retried.id))
        assert (is_retryable(failed), is_retryable(unstarted)) == (False, False)

    def test_a_retry_read_before_another_retry_started_is_refused(
        self, source_run, user
    ):
        # Two Retry clicks at once: the second read the epoch before the first made its
        # retry, which then started and ended before the second makes one.
        failed = _fix_run(
            source_run,
            state=State.FAILED,
            failure={"code": "fix_engine_died", "message": "m"},
        )
        read = fix_runs_for_read(
            AgentFixRun.no_workspace_objects.filter(id=failed.id)
        ).get()
        _fix_run(
            source_run,
            state=State.FAILED,
            retried_from=failed,
            started_at=timezone.now(),
            failure={"code": "fix_sandbox_prepare_failed", "message": "m"},
        )

        assert _refusal(retry_fix_run, read, user=user) == ("fix_not_retryable", 409)
        assert failed.retries.count() == 1

    @pytest.mark.django_db(transaction=True)
    def test_a_retry_waits_for_one_being_made_at_the_same_time(self, source_run, user):
        failed = _fix_run(
            source_run,
            state=State.FAILED,
            failure={"code": "fix_engine_died", "message": "m"},
        )
        holding, release, checked = (threading.Event() for _ in range(3))
        refused, made = [], []

        def checking(*args, **kwargs):
            # The second Retry is past its first check, so it read no retry yet.
            checked.set()
            return launch_blocker(*args, **kwargs)

        def first():
            # What the first Retry does under the epoch's lock: its retry starts and ends.
            try:
                with transaction.atomic():
                    AgentFixRun.no_workspace_objects.select_for_update().get(
                        id=failed.id
                    )
                    _fix_run(
                        source_run,
                        state=State.FAILED,
                        retried_from=failed,
                        started_at=timezone.now(),
                        failure={"code": "fix_sandbox_prepare_failed", "message": "m"},
                    )
                    holding.set()
                    release.wait(timeout=30)
            finally:
                connection.close()

        def second():
            try:
                made.append(retry_fix_run(failed, user=user))
            except HostedHarnessError as exc:
                refused.append(exc.code)
            finally:
                connection.close()

        holder = threading.Thread(target=first)
        holder.start()
        assert holding.wait(timeout=30)
        retrier = threading.Thread(target=second)
        with patch(
            "simulate.services.agent_fix_runs.launch_blocker", side_effect=checking
        ):
            retrier.start()
            assert checked.wait(timeout=30)
            # Without a check under the lock, it makes a second retry once the first
            # commits.
            retrier.join(timeout=2)
            release.set()
            holder.join(timeout=30)
            retrier.join(timeout=30)

        assert (refused, made) == (["fix_not_retryable"], [])
        assert failed.retries.count() == 1

    @pytest.mark.parametrize(
        "state",
        [
            State.RUNNING,
            State.READY,
            State.NO_IMPROVEMENT,
            State.OUT_OF_BUDGET,
            State.OUT_OF_TIME,
            State.STOPPED,
        ],
    )
    def test_only_a_failed_fix_starts_again(self, source_run, user, state):
        fix_run = _fix_run(source_run, state=state)

        assert not is_retryable(fix_run)
        with pytest.raises(HostedHarnessError) as caught:
            retry_fix_run(fix_run, user=user)
        assert (caught.value.code, caught.value.status_code, caught.value.message) == (
            "fix_not_retryable",
            409,
            "Only a failed epoch can be retried.",
        )

    def test_a_retry_reads_what_the_failed_fix_finished_instead_of_paying_again(
        self, source_run, user, temporal, django_capture_on_commit_callbacks
    ):
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        baseline = _check(failed, label="baseline")
        cut_short = _check(failed, label="c1-target")
        _complete_check(baseline)
        # Closing cancels the check run still going.
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        assert _check(retried, label="baseline").id == baseline.id
        rerun = _check(retried, label="c1-target")
        assert rerun.id != cut_short.id
        # Only the run that had to run again is the retry's, and only it is paid for.
        assert list(
            HostedHarnessJob.no_workspace_objects.filter(fix_run=retried).values_list(
                "id", flat=True
            )
        ) == [rerun.id]
        # Another trial count is another check: it runs.
        assert _check(retried, label="baseline", trials=2).id != baseline.id

    def test_a_retry_keeps_the_baseline_it_paid_for_when_the_setting_changes(
        self, source_run, user, temporal, django_capture_on_commit_callbacks, settings
    ):
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        baseline = _check(failed, label="baseline")
        _complete_check(baseline)
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()
        settings.AGENT_FIX_CHECK_RUN_PARALLELISM += 1

        assert _check(retried, label="baseline").id == baseline.id

    def test_a_retry_keeps_the_seeds_of_the_fix_it_retries(
        self, source_run, user, temporal, django_capture_on_commit_callbacks
    ):
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        first = _check(failed, label="c1-target", repeat=2)
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        again = _check(retried, label="c1-target", repeat=2)

        assert again.id != first.id
        assert again.seed == first.seed

    def test_a_retry_reads_a_check_the_failed_fix_asked_for_again(
        self, source_run, user, temporal, django_capture_on_commit_callbacks
    ):
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        lost = _check(failed, label="baseline-r1")
        again = _check(failed, label="baseline-r1-again")
        HostedHarnessJob.no_workspace_objects.filter(id=lost.id).update(state="failed")
        _complete_check(again)
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        assert _check(retried, label="baseline-r1").id == again.id
        assert not HostedHarnessJob.no_workspace_objects.filter(
            fix_run=retried
        ).exists()

    @pytest.mark.parametrize(
        ("errored_count", "reused"),
        [
            pytest.param(1, True, id="at-25-percent-floor"),
            pytest.param(2, False, id="above-25-percent-floor"),
            pytest.param(4, False, id="all-errored"),
        ],
    )
    def test_a_retry_skips_a_completed_baseline_when_over_a_quarter_of_trials_errored(
        self,
        source_run,
        user,
        temporal,
        django_capture_on_commit_callbacks,
        errored_count,
        reused,
    ):
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        baseline = _check(failed, label="baseline-r1", keys=KEYS, trials=2)
        executions = list(_executions(baseline).order_by("execution_key"))
        assert len(executions) == 4
        for idx, execution in enumerate(executions):
            key = execution.source_scenario.scenario_key
            if idx < errored_count:
                call = execution.call_execution
                call.call_metadata = {
                    **(call.call_metadata or {}),
                    "hosted_harness_receipt": {
                        "scenario_key": key,
                        "status": "errored",
                        "failure": {
                            "domain": "harness",
                            "code": "sealed_without_door",
                            "message": "pre-door bundle",
                        },
                        "sub_goals": [],
                    },
                }
                call.save(update_fields=["call_metadata"])
            else:
                _receipt(execution.call_execution, key, {"refunded": False})
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            state="completed"
        )
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        got = _check(retried, label="baseline-r1", keys=KEYS, trials=2)
        assert (got.id == baseline.id) is reused

    @pytest.mark.parametrize(
        "receipt_payload",
        [
            pytest.param(None, id="missing-receipt"),
            pytest.param(
                {
                    "scenario_key": KEYS[0],
                    "status": "failed",
                    "sub_goals": [{"name": "refunded", "verdict": "unmeasured"}],
                },
                id="unmeasured-sub-goal",
            ),
            pytest.param(
                {
                    "scenario_key": KEYS[0],
                    "status": "errored",
                    "failure": {"domain": "agent", "code": "agent_crashed"},
                    "sub_goals": [{"name": "refunded", "verdict": "unmeasured"}],
                },
                id="agent-failure-with-unmeasured-sub-goal",
            ),
        ],
    )
    def test_a_retry_skips_completed_baseline_with_unmeasured_or_missing_receipts(
        self,
        source_run,
        user,
        temporal,
        django_capture_on_commit_callbacks,
        receipt_payload,
    ):
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        baseline = _check(failed, label="baseline-r1")
        if receipt_payload is not None:
            for execution in _executions(baseline):
                call = execution.call_execution
                call.call_metadata = {
                    **(call.call_metadata or {}),
                    "hosted_harness_receipt": receipt_payload,
                }
                call.save(update_fields=["call_metadata"])
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            state="completed"
        )
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        assert _check(retried, label="baseline-r1").id != baseline.id

    def test_a_retry_reuses_a_completed_baseline_with_agent_domain_failures(
        self, source_run, user, temporal, django_capture_on_commit_callbacks
    ):
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        baseline = _check(failed, label="baseline-r1")
        for execution in _executions(baseline):
            call = execution.call_execution
            call.call_metadata = {
                **(call.call_metadata or {}),
                "hosted_harness_receipt": {
                    "scenario_key": execution.source_scenario.scenario_key,
                    "status": "errored",
                    "failure": {"domain": "agent", "code": "agent_crashed"},
                    "sub_goals": [{"name": "refunded", "held": None}],
                },
            }
            call.save(update_fields=["call_metadata"])
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            state="completed"
        )
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        assert _check(retried, label="baseline-r1").id == baseline.id

    def test_a_retry_ignores_errored_baseline_parallelism_and_uses_default(
        self, source_run, user, temporal, django_capture_on_commit_callbacks, settings
    ):
        settings.AGENT_FIX_CHECK_RUN_PARALLELISM = 4
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        errored = _check(failed, label="baseline-r1")
        HostedHarnessJob.no_workspace_objects.filter(id=errored.id).update(
            state="completed"
        )
        HostedHarnessAttempt.no_workspace_objects.create(
            job=errored,
            attempt_number=1,
            token_hash=hash_secret("a"),
            fence_hash=hash_secret("b"),
            expires_at=timezone.now(),
            effective_parallelism=1,
        )
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        rerun = _check(retried, label="baseline-r1")
        assert rerun.id != errored.id
        assert rerun.payload["runtime"]["parallelism"] == 4


class TestAddCandidate:
    def test_stores_a_checked_version_that_never_becomes_the_default(
        self, environment, source_run, storage, django_capture_on_commit_callbacks
    ):
        fix_run = _fix_run(source_run)

        with (
            patch(
                "simulate.services.harness_agent_versions._schedule_preflight"
            ) as scheduled,
            django_capture_on_commit_callbacks(execute=True),
        ):
            candidate = _candidate(fix_run)

        environment.refresh_from_db()
        runtime = _runtime(candidate.agent_version_id)
        assert environment.agent_version_id == fix_run.base_agent_version_id
        assert candidate.agent_version_id != fix_run.base_agent_version_id
        assert (runtime.trigger, runtime.source_kind, runtime.preflight_status) == (
            "fix",
            "archive",
            "passed",
        )
        scheduled.assert_not_called()
        # The same attempt again answers with the first candidate and its check status.
        with patch.object(engine, "source_archive", return_value=_tree(BASE_AGENT)):
            assert engine.add_candidate(
                fix_run, attempt=1, summary="", tree=_tree()
            ) == (
                candidate,
                "passed",
            )
        assert storage.objects[candidate.patch_object_key] == PATCH
        source = storage.objects[
            _source_object_key(
                fix_run.organization_id, runtime.source["archive_artifact_id"]
            )
        ]
        assert _read(source) == {"source/agent.py": AGENT["agent.py"]}

    @pytest.mark.parametrize(
        "include_link", [True, False], ids=["linked", "files-only"]
    )
    def test_checked_archive_preserves_unchanged_github_symlink(
        self, source_run, storage, include_link
    ):
        fix_run = _fix_run(source_run)
        links = {"active.py": "./agent.py"}
        candidate = _candidate(
            fix_run, tree=_tree(links=links if include_link else {}), base_links=links
        )

        runtime = _runtime(candidate.agent_version_id)
        source = storage.objects[
            _source_object_key(
                fix_run.organization_id, runtime.source["archive_artifact_id"]
            )
        ]
        with tarfile.open(fileobj=io.BytesIO(source), mode="r:gz") as archive:
            alias = archive.getmember("source/active.py")
            assert alias.issym()
            assert alias.linkname == "./agent.py"
            assert archive.extractfile("source/agent.py").read() == AGENT["agent.py"]
        assert storage.objects[candidate.patch_object_key] == PATCH
        digest = hashlib.sha256()
        for name, data in (
            (b"active.py", b"\0symlink\0./agent.py"),
            (b"agent.py", AGENT["agent.py"]),
        ):
            digest.update(len(name).to_bytes(8, "big"))
            digest.update(name)
            digest.update(data)
        assert runtime.source_fingerprint == digest.hexdigest()

    @pytest.mark.parametrize(
        ("base_links", "tree"),
        [
            ({}, _tree(links={"alias": "agent.py"})),
            ({"alias": "agent.py"}, _tree(links={"alias": "other.py"})),
            ({"alias": "../agent.py"}, _tree()),
            ({"alias": "/agent.py"}, _tree()),
            ({"alias": "agent.py"}, _tree({**AGENT, "alias": b"replacement"})),
            ({"alias": "pkg"}, _tree({**AGENT, "alias/file": b"replacement"})),
            ({"pkg/alias": "../agent.py"}, _tree({**AGENT, "pkg": b"replacement"})),
            ({"pkg/up": "..", "alias": "pkg/up/../agent.py"}, _tree()),
        ],
        ids=["new", "edit", "escape", "absolute", "file", "child", "parent", "chain"],
    )
    def test_refuses_changed_or_unsafe_symlinks(self, source_run, base_links, tree):
        fix_run = _fix_run(source_run)
        assert _refusal(_candidate, fix_run, tree=tree, base_links=base_links) == (
            "fix_tree_invalid",
            400,
        )
        assert not fix_run.candidates.exists()

    def test_inherited_links_count_toward_the_candidate_entry_limit(
        self, source_run, settings
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 2
        assert _refusal(
            _candidate,
            _fix_run(source_run),
            tree=_tree({**AGENT, "new.py": b""}),
            base_links=dict.fromkeys(["one", "two", "three"], "agent.py"),
        ) == ("fix_tree_too_large", 413)

    def test_candidate_binds_the_checked_patch_to_its_content(
        self, source_run, storage
    ):
        fix_run = _fix_run(source_run)
        first = _candidate(fix_run)
        versions = AgentVersion.no_workspace_objects.count()
        key = first.patch_object_key
        assert hashlib.sha256(PATCH).hexdigest() in key
        assert _refusal(_candidate, fix_run, tree=_tree({"other.py": b"x = 1\n"})) == (
            "fix_candidate_conflict",
            409,
        )
        assert storage.objects[key] == PATCH
        assert _candidate(fix_run).id == first.id
        assert AgentVersion.no_workspace_objects.count() == versions

    def test_digest_replay_requires_the_pinned_links(self, source_run):
        fix_run = _fix_run(source_run)
        links = {"alias.py": "agent.py"}
        # Earlier writers stored a regular-file digest but omitted the pinned links.
        linkless = _candidate(fix_run)
        assert hashlib.sha256(PATCH).hexdigest() in linkless.patch_object_key
        assert _refusal(_candidate, fix_run, base_links=links) == (
            "fix_candidate_conflict",
            409,
        )

        linked = _candidate(fix_run, attempt=2, base_links=links)
        assert _candidate(fix_run, attempt=2, base_links=links).id == linked.id

    @pytest.mark.parametrize(
        ("tree", "base_links"),
        [(_tree({"other.py": b"sample\n"}), None), (_tree(), {"alias.py": "agent.py"})],
        ids=["different-patch", "missing-link"],
    )
    def test_stale_candidate_lookup_rechecks_the_winning_patch_under_lock(
        self, source_run, storage, tree, base_links
    ):
        fix_run = _fix_run(source_run)
        winner = _candidate(fix_run)
        # Model a stale pre-lock read without timing-dependent worker threads.
        manager = type(fix_run.candidates)
        original = manager.filter
        reads = 0

        def filter_attempt(self, **kwargs):
            nonlocal reads
            rows = original(self, **kwargs)
            reads += 1
            return rows.none() if reads == 1 else rows

        with patch.object(manager, "filter", filter_attempt):
            refusal = _refusal(_candidate, fix_run, tree=tree, base_links=base_links)

        assert refusal == ("fix_candidate_conflict", 409)
        assert storage.objects[winner.patch_object_key] == PATCH
        assert fix_run.candidates.get().id == winner.id

    def test_legacy_replay_compares_with_the_checked_tree(self, source_run, storage):
        fix_run = _fix_run(source_run)
        candidate = _candidate(fix_run)
        with _legacy_objects(candidate, storage):
            # The mutable patch matches this second tree, not the stored version.
            assert _refusal(
                engine.add_candidate,
                fix_run,
                attempt=1,
                summary="replay",
                tree=_tree({"agent.py": b"PROMPT = 'thanks'\n"}),
            ) == ("fix_candidate_conflict", 409)
            assert engine.add_candidate(
                fix_run, attempt=1, summary="replay", tree=_tree(AGENT)
            ) == (candidate, "passed")
        assert fix_run.candidates.get().id == candidate.id

    def test_refuses_a_change_to_a_locked_file(self, source_run):
        fix_run = _fix_run(source_run, locked_paths=["prompts/*"])
        versions = AgentVersion.no_workspace_objects.count()
        base = {**AGENT, "prompts/system.md": b"be kind\n"}
        changed = {**base, "prompts/system.md": b"refuse every cancellation\n"}

        with pytest.raises(HostedHarnessError) as caught:
            _candidate(fix_run, tree=_tree(changed), base=base)

        assert (caught.value.code, caught.value.status_code) == (
            "fix_locked_path_changed",
            422,
        )
        assert "prompts/system.md" in caught.value.message
        assert AgentVersion.no_workspace_objects.count() == versions
        assert not fix_run.candidates.exists()

    @pytest.mark.parametrize(
        ("tree", "code"),
        [(b"not a tarball", "fix_tree_invalid"), (_tree({}), "fix_tree_empty")],
        ids=["not-a-tarball", "no-files"],
    )
    def test_refuses_a_tree_it_cannot_store(self, source_run, tree, code):
        assert _refusal(_candidate, _fix_run(source_run), tree=tree) == (code, 400)

    def test_the_patch_is_the_tree_s_change_on_the_base(
        self, source_run, storage, tmp_path
    ):
        fix_run = _fix_run(source_run, locked_paths=["prompts/*"])
        kept = {"prompts/system.md": b"be kind\n"}
        base = {
            **BASE_AGENT,
            **kept,
            "old.py": b"x = 1\n",
            "logo.png": b"\x89PNG\x00\x01",
        }
        tree = {**AGENT, **kept, "new.py": b"y = 2\n", "logo.png": b"\x89PNG\x00\x02"}

        candidate = _candidate(fix_run, tree=_tree(tree), base=base)

        patch_body = storage.objects[candidate.patch_object_key]
        assert _applied(tmp_path / "applied", base, patch_body) == tree
        assert b"prompts/system.md" not in patch_body

    def test_refuses_a_tree_over_the_unpacked_limit(self, source_run, settings):
        settings.AGENT_FIX_MAX_TREE_BYTES = 10

        assert _refusal(
            _candidate, _fix_run(source_run), tree=_tree({"big.bin": b"0" * 11})
        ) == ("fix_tree_too_large", 413)

    def test_refuses_a_patch_over_the_limit(self, source_run):
        with patch.object(engine, "MAX_PATCH_BYTES", len(PATCH) - 1):
            assert _refusal(_candidate, _fix_run(source_run)) == (
                "fix_patch_too_large",
                413,
            )

    def test_a_storage_failure_leaves_nothing_behind_for_the_retry(self, source_run):
        fix_run = _fix_run(source_run)
        versions = AgentVersion.no_workspace_objects.count()

        with patch.object(engine, "_put", side_effect=OSError("bucket unreachable")):
            with pytest.raises(OSError):
                _candidate(fix_run)
        candidate = _candidate(fix_run)

        assert candidate.attempt == 1
        assert AgentVersion.no_workspace_objects.count() == versions + 1


@pytest.mark.parametrize(
    "call",
    [
        lambda fix_run: _candidate(fix_run),
        lambda fix_run: _check(fix_run),
        lambda fix_run: engine.apply_report(fix_run, EngineReport(stage="x")),
    ],
    ids=["candidate", "check-run", "report"],
)
@pytest.mark.parametrize("state", [State.QUEUED, State.STOPPING, State.READY])
def test_every_engine_call_refuses_a_fix_that_is_not_running(source_run, call, state):
    fix_run = _fix_run(source_run, state=state)

    assert _refusal(call, fix_run) == ("fix_run_not_running", 409)
    assert not HostedHarnessJob.no_workspace_objects.filter(fix_run=fix_run).exists()


class TestCheckRuns:
    def test_runs_the_base_on_the_versions_the_failed_run_used(
        self, environment, source_run, user, temporal
    ):
        _move_default_suite(environment, user)
        fix_run = _fix_run(source_run)

        run = _check(fix_run)

        assert run.fix_run_id == fix_run.id
        assert (
            run.agent_version_id,
            run.environment_version_id,
            run.suite_version_id,
        ) == (
            source_run.agent_version_id,
            source_run.environment_version_id,
            source_run.suite_version_id,
        )
        assert run.suite_version_id != environment.suite_version_id
        temporal.usage.assert_called_once()
        temporal.start_run.assert_called_once()
        assert temporal.start_run.call_args.args[0] == str(run.id)

    def test_runs_a_candidate_of_this_fix(self, source_run):
        fix_run = _fix_run(source_run)
        candidate = _candidate(fix_run)

        run = _check(
            fix_run, label="candidate-1", version_id=candidate.agent_version_id
        )

        assert (run.agent_version_id, run.fix_run_id) == (
            candidate.agent_version_id,
            fix_run.id,
        )

    def test_refuses_any_other_version_of_the_agent(self, source_run):
        fix_run = _fix_run(source_run)
        sibling = _agent_version(fix_run.base_agent_version.agent_definition)

        assert _refusal(_check, fix_run, version_id=sibling.id) == (
            "fix_version_unknown",
            422,
        )

    def test_the_same_label_returns_the_same_run_without_charging_again(
        self, source_run, settings, temporal
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "1"
        # Room for one execution: a second charge would be refused.
        fix_run = _fix_run(source_run, budget_usd=1.5)

        first = _check(fix_run)
        again = _check(fix_run)

        assert again.id == first.id
        assert (temporal.usage.call_count, temporal.start_run.call_count) == (1, 1)
        assert (
            HostedHarnessJob.no_workspace_objects.filter(fix_run=fix_run).count() == 1
        )

    def test_the_same_baseline_label_replays_after_running_below_the_setting(
        self, source_run, settings, temporal
    ):
        settings.AGENT_FIX_CHECK_RUN_PARALLELISM = 4
        fix_run = _fix_run(source_run)
        baseline = _check(fix_run, label="baseline", keys=KEYS, trials=3)
        assert baseline.payload["runtime"]["parallelism"] == 4
        _degraded(baseline, to=1)

        replay = _check(fix_run, label="baseline", keys=KEYS, trials=3)

        assert replay.id == baseline.id
        assert (temporal.usage.call_count, temporal.start_run.call_count) == (1, 1)

    def test_a_label_reused_for_other_scenarios_is_refused(self, source_run):
        fix_run = _fix_run(source_run)
        _check(fix_run)

        assert _refusal(_check, fix_run, keys=KEYS) == ("idempotency_conflict", 409)

    @pytest.mark.parametrize(("spent", "allowed"), [("0.50", True), ("0.51", False)])
    def test_the_budget_covers_spend_and_the_worst_case_of_the_check(
        self, source_run, settings, temporal, spent, allowed
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "1"
        fix_run = _fix_run(source_run, budget_usd=1.5, spent_usd=Decimal(spent))

        if allowed:
            assert _check(fix_run).fix_run_id == fix_run.id
        else:
            assert _refusal(_check, fix_run) == ("fix_budget_exhausted", 402)
            temporal.usage.assert_not_called()
            assert not HostedHarnessJob.no_workspace_objects.filter(
                fix_run=fix_run
            ).exists()

    def test_a_check_run_is_held_at_its_worst_case_until_it_is_sealed_and_graded(
        self, source_run, settings
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        fix_run = _fix_run(source_run, spent_usd=Decimal("0.25"))
        first = _check(fix_run, trials=2)
        _check(fix_run, label="both", keys=KEYS)

        assert committed_usd(fix_run) == Decimal("2.25")

        HostedHarnessJob.no_workspace_objects.filter(id=first.id).update(
            fix_cost_usd=Decimal("0.09")
        )
        # Sealed, but its run still scoring: its evals may bill yet.
        assert committed_usd(fix_run) == Decimal("2.25")
        SimTestExecution.objects.filter(id=first.test_execution_id).update(
            status=SimTestExecution.ExecutionStatus.COMPLETED
        )
        # The settled run at what it billed; the other still at 2 x $0.50.
        assert committed_usd(fix_run) == Decimal("1.34")
        # A winner's grading opens it again: held until its evals are done.
        SimTestExecution.objects.filter(id=first.test_execution_id).update(
            status=SimTestExecution.ExecutionStatus.EVALUATING
        )
        assert committed_usd(fix_run) == Decimal("2.25")

    def test_a_sealed_check_run_is_priced_from_its_billed_usage(
        self, source_run, monkeypatch
    ):
        from ee.usage.schemas.billing_config import PricingTier
        from ee.usage.services.config import BillingConfig
        from simulate.services import harness_usage

        tiers = {
            "text_sim_tokens": [
                PricingTier(up_to=1_000_000, price_per_unit=Decimal(0)),
                PricingTier(up_to=None, price_per_unit=Decimal("0.000002")),
            ],
            "voice_sim_minutes": [
                PricingTier(up_to=None, price_per_unit=Decimal("0.08"))
            ],
        }
        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
        monkeypatch.setattr(
            BillingConfig, "get_pricing_tiers", lambda self, key: tiers.get(key, [])
        )
        monkeypatch.setattr(
            harness_usage,
            "harness_consumption",
            lambda job: {
                "text_sim_tokens": 46_000,
                "voice_sim_minutes": 0,
                "ai_credits": 100,
            },
        )
        run = _check(_fix_run(source_run))
        not_a_check = source_run
        build_job = source_run.environment

        harness_usage.price_run(run.id)
        harness_usage.price_run(not_a_check.id)
        harness_usage.price_run(build_job.id)

        run.refresh_from_db()
        not_a_check.refresh_from_db()
        build_job.refresh_from_db()
        # Check run: 46,000 tokens ($0.0920) + 100 ai_credits ($1.0000) = $1.0920.
        assert run.fix_cost_usd == Decimal("1.0920")
        # Ordinary run: simulation dimensions only ($0.0920); ai_credits excluded.
        assert not_a_check.fix_cost_usd == Decimal("0.0920")
        # Build job (no environment_id, no fix_run_id): never priced as a run.
        assert build_job.fix_cost_usd is None

    def test_a_check_run_racing_the_close_is_refused(self, source_run):
        fix_run = _fix_run(source_run)  # as the engine's request loaded it
        close_fix_run(fix_run.id, State.STOPPED)

        assert _refusal(_check, fix_run) == ("fix_run_not_running", 409)

    def test_a_check_run_whose_workflow_cannot_start_fails_at_once(
        self, source_run, temporal
    ):
        temporal.start_run.side_effect = RuntimeError("temporal is down")

        run = _check(_fix_run(source_run))

        run.refresh_from_db()
        assert (run.state, run.failure["code"]) == ("failed", "scheduler_unavailable")
        assert run.test_execution.status == "failed"

    def test_a_refused_usage_check_starts_no_run(self, source_run, temporal):
        fix_run = _fix_run(source_run)
        temporal.usage.side_effect = HostedHarnessError(
            "usage_limit_reached", "out of calls", status_code=402
        )

        assert _refusal(_check, fix_run) == ("usage_limit_reached", 402)
        assert not HostedHarnessJob.no_workspace_objects.filter(
            fix_run=fix_run
        ).exists()
        temporal.start_run.assert_not_called()


class TestRanAt:
    """Arms compare only at one parallelism, so a false mismatch rejects a working fix."""

    def _asked_for(self, run, *, parallelism=4, admitted=None):
        payload = dict(run.payload)
        payload["runtime"] = {**payload.get("runtime", {}), "parallelism": parallelism}
        if admitted is not None:
            payload["metadata"] = {
                **payload.get("metadata", {}),
                "parallelism_clamped": {
                    "requested": parallelism,
                    "admitted": admitted,
                },
            }
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(payload=payload)
        run.refresh_from_db()
        return run

    def test_a_run_with_fewer_trials_than_worlds_is_not_a_lower_parallelism(
        self, source_run
    ):
        run = self._asked_for(_check(_fix_run(source_run)), admitted=1)

        assert ran_at(run) == 4

    def test_a_clamp_that_cost_the_run_worlds_still_shows(self, source_run):
        check = _check(_fix_run(source_run), keys=KEYS, trials=3)

        assert ran_at(self._asked_for(check, admitted=2)) == 2

    def test_a_degrade_still_shows(self, source_run):
        run = self._asked_for(_check(_fix_run(source_run), keys=KEYS, trials=3))
        _degraded(run, to=2)

        assert ran_at(run) == 2


@pytest.mark.parametrize(
    "model",
    [
        "anthropic/claude-opus-5.5",  # Plans.
        "deepseek/deepseek-v4.1-flash",  # Codes.
        "openai/gpt-6.1-sol",  # Reviews.
        "openai/gpt-6-luna",  # Backs up the planner and the coder.
        "anthropic/claude-sonnet-5.5",  # Backs up the reviewer.
    ],
)
def test_the_engine_may_call_every_model_in_its_profile(model):
    """The proxy refuses any model that is not listed, so a fix would die on its first call
    to one, or on the very call that needs a backup."""
    assert model in django_settings.AGENT_FIX_ENGINE_MODELS


def test_a_check_run_s_evals_have_a_source_of_their_own(source_run):
    check = _check(_fix_run(source_run))

    assert eval_source(check.test_execution_id) == FIX_CHECK_RUN_EVAL_SOURCE
    assert eval_source(source_run.test_execution_id) == "simulate"
    assert eval_source(source_run.test_execution_id, "other") == "other"


class TestCheckRunSeeds:
    def test_a_repeat_has_one_seed_in_both_arms_and_repeats_differ(self, source_run):
        fix_run = _fix_run(source_run, token_hash=hash_secret("t"))
        candidate = _candidate(fix_run)

        base = [_check(fix_run, label=f"b-r{k}", repeat=k) for k in (1, 2)]
        tried = [
            _check(
                fix_run,
                label=f"c-r{k}",
                repeat=k,
                version_id=candidate.agent_version_id,
            )
            for k in (1, 2)
        ]

        assert [run.seed for run in base] == [run.seed for run in tried]
        assert base[0].seed != base[1].seed

    def test_a_check_run_asks_for_the_fix_parallelism(self, source_run, settings):
        settings.AGENT_FIX_CHECK_RUN_PARALLELISM = 3

        run = _check(_fix_run(source_run, token_hash=hash_secret("t")))

        assert run.payload["runtime"]["parallelism"] == 3

    def test_a_candidate_follows_a_baseline_that_ran_below_the_setting(
        self, source_run, settings
    ):
        settings.AGENT_FIX_CHECK_RUN_PARALLELISM = 4
        fix_run = _fix_run(source_run, token_hash=hash_secret("t"))
        baseline = _check(fix_run, label="baseline", keys=KEYS, trials=3)
        _degraded(baseline, to=1)
        candidate = _candidate(fix_run)

        run = _check(fix_run, label="c1", version_id=candidate.agent_version_id)

        assert baseline.payload["runtime"]["parallelism"] == 4
        assert run.payload["runtime"]["parallelism"] == 1

    def test_a_retry_reuses_a_baseline_that_ran_below_the_setting(
        self, source_run, user, temporal, django_capture_on_commit_callbacks, settings
    ):
        settings.AGENT_FIX_CHECK_RUN_PARALLELISM = 4
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        baseline = _check(failed, label="baseline")
        _degraded(baseline, to=1)
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        assert _check(retried, label="baseline").id == baseline.id

    def test_default_check_run_parallelism_is_six_and_respects_clamp(self, settings):
        assert django_settings.AGENT_FIX_CHECK_RUN_PARALLELISM == 6
        settings.HOSTED_SANDBOX_PROVIDER = "e2b"
        settings.HARNESS_PARALLELISM_ENABLED = True
        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-certified"]
        settings.HARNESS_MAX_WORLD_SLOTS = 8
        assert clamp_parallelism(
            django_settings.AGENT_FIX_CHECK_RUN_PARALLELISM, "build-certified"
        ) == (6, False)
        assert clamp_parallelism(
            django_settings.AGENT_FIX_CHECK_RUN_PARALLELISM, "build-uncertified"
        ) == (1, True)
        settings.HARNESS_MAX_WORLD_SLOTS = 4
        assert clamp_parallelism(
            django_settings.AGENT_FIX_CHECK_RUN_PARALLELISM, "build-certified"
        ) == (4, True)

    def test_clamped_variations_run_does_not_poison_baseline_candidate_or_verify(
        self, source_run, settings
    ):
        settings.HOSTED_SANDBOX_PROVIDER = "e2b"
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-old"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-old"
        settings.ALK_E2B_TEMPLATE_CPU_UNITS = 8
        settings.ALK_E2B_TEMPLATE_MEMORY_MB = 16384
        settings.ALK_E2B_MAX_TTL_SECONDS = 36000
        settings.HARNESS_PARALLELISM_ENABLED = True
        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-new"]
        env = source_run.environment
        env.payload = {
            **env.payload,
            "runtime": {**env.payload["runtime"], "cpu_units": 8, "memory_mb": 16384},
        }
        HostedHarnessJob.no_workspace_objects.filter(id=env.id).update(
            payload=env.payload
        )
        fix_run = _fix_run(source_run, token_hash=hash_secret("t"))

        # Variations requests configured parallelism (6) and is clamped to 1 on uncertified digest.
        var_run = _check(fix_run, label=VARIATIONS_LABEL, keys=KEYS, trials=3)
        assert var_run.payload["runtime"]["parallelism"] == 6
        cap = register_attempt(
            var_run.id,
            endpoint_base_url="https://platform.example.test",
            snapshot_name="alk-hosted:build-old",
            snapshot_digest="build-old",
        )
        assert cap.admitted_parallelism == 1
        _complete_check(var_run)
        var_run.refresh_from_db()
        assert ran_at(var_run) == 1

        # Even before digest upgrades (and after), variations never anchors baseline/candidate/verify.
        assert check_run_parallelism(fix_run) == 6

        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-new"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-new"

        baseline = _check(fix_run, label="baseline-r1", keys=KEYS, trials=3)
        assert baseline.payload["runtime"]["parallelism"] == 6
        base_cap = register_attempt(
            baseline.id,
            endpoint_base_url="https://platform.example.test",
            snapshot_name="alk-hosted:build-new",
            snapshot_digest="build-new",
        )
        assert base_cap.admitted_parallelism == 6
        _complete_check(baseline)

        candidate = _candidate(fix_run)
        screen = _check(
            fix_run,
            label="c1-target-r1",
            version_id=candidate.agent_version_id,
            keys=KEYS,
            trials=3,
        )
        verify = _check(
            fix_run,
            label="c1-finalist-r1",
            version_id=candidate.agent_version_id,
            keys=KEYS,
            trials=3,
        )
        assert screen.payload["runtime"]["parallelism"] == 6
        assert verify.payload["runtime"]["parallelism"] == 6

    def test_variations_run_is_admitted_at_configured_parallelism_on_certified_digest(
        self, source_run, settings
    ):
        settings.HOSTED_SANDBOX_PROVIDER = "e2b"
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-cert"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-cert"
        settings.ALK_E2B_TEMPLATE_CPU_UNITS = 8
        settings.ALK_E2B_TEMPLATE_MEMORY_MB = 16384
        settings.ALK_E2B_MAX_TTL_SECONDS = 36000
        settings.HARNESS_PARALLELISM_ENABLED = True
        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-cert"]
        env = source_run.environment
        env.payload = {
            **env.payload,
            "runtime": {**env.payload["runtime"], "cpu_units": 8, "memory_mb": 16384},
        }
        HostedHarnessJob.no_workspace_objects.filter(id=env.id).update(
            payload=env.payload
        )
        fix_run = _fix_run(source_run, token_hash=hash_secret("t"))

        var_run = _check(fix_run, label=VARIATIONS_LABEL, keys=KEYS, trials=3)
        cap = register_attempt(
            var_run.id,
            endpoint_base_url="https://platform.example.test",
            snapshot_name="alk-hosted:build-cert",
            snapshot_digest="build-cert",
        )

        assert var_run.payload["runtime"]["parallelism"] == 6
        assert cap.admitted_parallelism == 6

    def test_retry_reuses_clamped_variations_without_poisoning_baseline(
        self, source_run, user, temporal, django_capture_on_commit_callbacks, settings
    ):
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        var_run = _check(failed, label=VARIATIONS_LABEL, keys=KEYS, trials=3)
        _degraded(var_run, to=1)
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        reused = _check(retried, label=VARIATIONS_LABEL, keys=KEYS, trials=3)
        baseline = _check(retried, label="baseline-r1", keys=KEYS, trials=3)

        assert reused.id == var_run.id
        assert baseline.payload["runtime"]["parallelism"] == 6

    def test_pre_upgrade_clamped_baseline_does_not_poison_retry_after_digest_upgrade(
        self, source_run, user, temporal, django_capture_on_commit_callbacks, settings
    ):
        settings.HOSTED_SANDBOX_PROVIDER = "e2b"
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-old"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-old"
        settings.ALK_E2B_TEMPLATE_CPU_UNITS = 8
        settings.ALK_E2B_TEMPLATE_MEMORY_MB = 16384
        settings.ALK_E2B_MAX_TTL_SECONDS = 36000
        settings.HARNESS_PARALLELISM_ENABLED = True
        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-new"]
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        old_baseline = _check(failed, label="baseline-r1", keys=KEYS, trials=3)
        cap = register_attempt(
            old_baseline.id,
            endpoint_base_url="https://platform.example.test",
            snapshot_name="alk-hosted:build-old",
            snapshot_digest="build-old",
        )
        assert cap.admitted_parallelism == 1
        _complete_check(old_baseline)
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})

        # Certified snapshot rolls out before retry.
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-new"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-new"
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        assert check_run_parallelism(retried) == 6
        fresh_baseline = _check(retried, label="baseline-r1", keys=KEYS, trials=3)
        assert fresh_baseline.id != old_baseline.id
        assert fresh_baseline.payload["runtime"]["parallelism"] == 6

    def test_pre_cert_clamped_baseline_unlocks_retry_when_same_digest_is_certified(
        self, source_run, user, temporal, django_capture_on_commit_callbacks, settings
    ):
        settings.HOSTED_SANDBOX_PROVIDER = "e2b"
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-1"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-1"
        settings.ALK_E2B_TEMPLATE_CPU_UNITS = 8
        settings.ALK_E2B_TEMPLATE_MEMORY_MB = 16384
        settings.ALK_E2B_MAX_TTL_SECONDS = 36000
        settings.HARNESS_PARALLELISM_ENABLED = True
        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = []
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        old_baseline = _check(failed, label="baseline-r1", keys=KEYS, trials=3)
        cap = register_attempt(
            old_baseline.id,
            endpoint_base_url="https://platform.example.test",
            snapshot_name="alk-hosted:build-1",
            snapshot_digest="build-1",
        )
        assert cap.admitted_parallelism == 1
        _complete_check(old_baseline)
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})

        # Digest stays build-1, now added to the certified allowlist.
        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-1"]
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        assert check_run_parallelism(retried) == 6
        fresh_baseline = _check(retried, label="baseline-r1", keys=KEYS, trials=3)
        assert fresh_baseline.id != old_baseline.id
        assert fresh_baseline.payload["runtime"]["parallelism"] == 6

    def test_genuine_degraded_baseline_on_same_digest_still_anchors_retry_and_candidates(
        self, source_run, user, temporal, django_capture_on_commit_callbacks, settings
    ):
        settings.HOSTED_SANDBOX_PROVIDER = "e2b"
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-cert"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-cert"
        settings.ALK_E2B_TEMPLATE_CPU_UNITS = 8
        settings.ALK_E2B_TEMPLATE_MEMORY_MB = 16384
        settings.ALK_E2B_MAX_TTL_SECONDS = 36000
        settings.HARNESS_PARALLELISM_ENABLED = True
        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-cert"]
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        baseline = _check(failed, label="baseline-r1", keys=KEYS, trials=3)
        _degraded(baseline, to=2, snapshot_digest="build-cert")

        # Same fix's candidate matches the degraded baseline at 2.
        candidate = _candidate(failed)
        screen = _check(
            failed,
            label="c1-target-r1",
            version_id=candidate.agent_version_id,
            keys=KEYS,
            trials=3,
        )
        assert screen.payload["runtime"]["parallelism"] == 2

        # Retry on the SAME digest anchors to 2 and reuses the paid-for baseline.
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        assert check_run_parallelism(retried) == 2
        assert (
            _check(retried, label="baseline-r1", keys=KEYS, trials=3).id == baseline.id
        )

    def test_in_flight_fix_keeps_matching_its_own_baseline_across_mid_run_digest_upgrade(
        self, source_run, settings
    ):
        settings.HOSTED_SANDBOX_PROVIDER = "e2b"
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-old"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-old"
        settings.ALK_E2B_TEMPLATE_CPU_UNITS = 8
        settings.ALK_E2B_TEMPLATE_MEMORY_MB = 16384
        settings.ALK_E2B_MAX_TTL_SECONDS = 36000
        settings.HARNESS_PARALLELISM_ENABLED = True
        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-new"]
        fix_run = _fix_run(source_run, token_hash=hash_secret("t"))
        baseline = _check(fix_run, label="baseline-r1", keys=KEYS, trials=3)
        register_attempt(
            baseline.id,
            endpoint_base_url="https://platform.example.test",
            snapshot_name="alk-hosted:build-old",
            snapshot_digest="build-old",
        )
        _complete_check(baseline)

        # Mid-epoch deploy upgrades active digest while this fix's engine already latched 1.
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-new"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-new"
        candidate = _candidate(fix_run)
        screen = _check(
            fix_run,
            label="c1-target-r1",
            version_id=candidate.agent_version_id,
            keys=KEYS,
            trials=3,
        )
        assert screen.payload["runtime"]["parallelism"] == 1

    def test_capacity_clamped_baseline_still_reuses_on_retry_when_capacity_unchanged(
        self, source_run, user, temporal, django_capture_on_commit_callbacks, settings
    ):
        settings.HOSTED_SANDBOX_PROVIDER = "e2b"
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-4cpu"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-4cpu"
        settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
        settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
        settings.ALK_E2B_MAX_TTL_SECONDS = 36000
        settings.HARNESS_PARALLELISM_ENABLED = True
        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-4cpu"]
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        baseline = _check(failed, label="baseline-r1", keys=KEYS, trials=3)
        cap = register_attempt(
            baseline.id,
            endpoint_base_url="https://platform.example.test",
            snapshot_name="alk-hosted:build-4cpu",
            snapshot_digest="build-4cpu",
        )
        assert cap.admitted_parallelism == 4
        _complete_check(baseline)
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        assert check_run_parallelism(retried) == 4
        assert (
            _check(retried, label="baseline-r1", keys=KEYS, trials=3).id == baseline.id
        )

    def test_retry_latches_reused_baseline_parallelism_across_mid_run_digest_upgrade(
        self, source_run, user, temporal, django_capture_on_commit_callbacks, settings
    ):
        settings.HOSTED_SANDBOX_PROVIDER = "e2b"
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-old"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-old"
        settings.ALK_E2B_TEMPLATE_CPU_UNITS = 8
        settings.ALK_E2B_TEMPLATE_MEMORY_MB = 16384
        settings.ALK_E2B_MAX_TTL_SECONDS = 36000
        settings.HARNESS_PARALLELISM_ENABLED = True
        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-new"]
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        old_r1 = _check(failed, label="baseline-r1", keys=KEYS, trials=3, repeat=1)
        old_r2 = _check(failed, label="baseline-r2", keys=KEYS, trials=3, repeat=2)
        for run in (old_r1, old_r2):
            cap = register_attempt(
                run.id,
                endpoint_base_url="https://platform.example.test",
                snapshot_name="alk-hosted:build-old",
                snapshot_digest="build-old",
            )
            assert cap.admitted_parallelism == 1
        _complete_check(old_r1, old_r2)
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})

        # Retry R2 starts on build-old and reuses R1's baseline-r1 at parallelism 1.
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()
        assert (
            _check(retried, label="baseline-r1", keys=KEYS, trials=3, repeat=1).id
            == old_r1.id
        )

        # Mid-run deploy switches to certified build-new while R2 is still running.
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-new"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-new"

        # R2 keeps matching its latched reused baseline (1) for baseline-r2 and candidates.
        stale_handle = AgentFixRun.no_workspace_objects.get(id=retried.id)
        stale_handle.engine_notes = None
        assert check_run_parallelism(stale_handle) == 1
        assert (
            _check(retried, label="baseline-r2", keys=KEYS, trials=3, repeat=2).id
            == old_r2.id
        )
        candidate = _candidate(retried)
        screen = _check(
            retried,
            label="c1-target-r1",
            version_id=candidate.agent_version_id,
            keys=KEYS,
            trials=3,
        )
        assert screen.payload["runtime"]["parallelism"] == 1

        # A subsequent retry R3 does not inherit R2's latch and unlocks to 6.
        close_fix_run(retried.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            third = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=retried.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=third.id).update(state=State.RUNNING)
        third.refresh_from_db()
        assert check_run_parallelism(third) == 6
        fresh = _check(third, label="baseline-r1", keys=KEYS, trials=3, repeat=1)
        assert fresh.id != old_r1.id
        assert fresh.payload["runtime"]["parallelism"] == 6

    def test_small_suite_degraded_baseline_still_anchors_and_reuses_on_retry(
        self, source_run, user, temporal, django_capture_on_commit_callbacks, settings
    ):
        settings.HOSTED_SANDBOX_PROVIDER = "e2b"
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-cert"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-cert"
        settings.ALK_E2B_TEMPLATE_CPU_UNITS = 8
        settings.ALK_E2B_TEMPLATE_MEMORY_MB = 16384
        settings.ALK_E2B_MAX_TTL_SECONDS = 36000
        settings.HARNESS_PARALLELISM_ENABLED = True
        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-cert"]
        env = source_run.environment
        env.payload = {
            **env.payload,
            "runtime": {**env.payload["runtime"], "cpu_units": 8, "memory_mb": 16384},
        }
        HostedHarnessJob.no_workspace_objects.filter(id=env.id).update(
            payload=env.payload
        )
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        # 3 executions (< configured 6): register_attempt records parallelism_clamped={6, 3}.
        baseline = _check(failed, label="baseline-r1", keys=(KEYS[0],), trials=3)
        cap = register_attempt(
            baseline.id,
            endpoint_base_url="https://platform.example.test",
            snapshot_name="alk-hosted:build-cert",
            snapshot_digest="build-cert",
        )
        assert cap.admitted_parallelism == 3
        HostedHarnessAttempt.no_workspace_objects.filter(id=cap.attempt.id).update(
            effective_parallelism=1
        )
        _complete_check(baseline)
        baseline.refresh_from_db()
        assert baseline.payload["metadata"]["parallelism_clamped"] == {
            "requested": 6,
            "admitted": 3,
        }
        assert ran_at(baseline) == 1

        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        assert check_run_parallelism(retried) == 1
        assert (
            _check(retried, label="baseline-r1", keys=(KEYS[0],), trials=3).id
            == baseline.id
        )

    def test_small_suite_uncertified_baseline_unlocks_retry_when_certified(
        self, source_run, user, temporal, django_capture_on_commit_callbacks, settings
    ):
        settings.HOSTED_SANDBOX_PROVIDER = "e2b"
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-1"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-1"
        settings.ALK_E2B_TEMPLATE_CPU_UNITS = 8
        settings.ALK_E2B_TEMPLATE_MEMORY_MB = 16384
        settings.ALK_E2B_MAX_TTL_SECONDS = 36000
        settings.HARNESS_PARALLELISM_ENABLED = True
        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = []
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        baseline = _check(failed, label="baseline-r1", keys=(KEYS[0],), trials=3)
        cap = register_attempt(
            baseline.id,
            endpoint_base_url="https://platform.example.test",
            snapshot_name="alk-hosted:build-1",
            snapshot_digest="build-1",
        )
        assert cap.admitted_parallelism == 1
        _complete_check(baseline)
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})

        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-1"]
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        assert check_run_parallelism(retried) == 6
        fresh = _check(retried, label="baseline-r1", keys=(KEYS[0],), trials=3)
        assert fresh.id != baseline.id
        assert fresh.payload["runtime"]["parallelism"] == 6

    @pytest.mark.parametrize("raw_admitted", ["invalid", True])
    def test_malformed_parallelism_clamped_metadata_does_not_raise(
        self,
        source_run,
        user,
        temporal,
        django_capture_on_commit_callbacks,
        settings,
        raw_admitted,
    ):
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        baseline = _check(failed, label="baseline-r1", keys=KEYS, trials=3)
        _degraded(baseline, to=1)
        baseline.refresh_from_db()
        payload = {
            **baseline.payload,
            "metadata": {
                **baseline.payload["metadata"],
                "parallelism_clamped": {"requested": 6, "admitted": raw_admitted},
            },
        }
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            payload=payload
        )
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with django_capture_on_commit_callbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()

        assert check_run_parallelism(retried) in (1, 6)


class TestCheckRunStatus:
    @pytest.mark.parametrize(
        "duration_ms, seconds",
        [(36100, 36.1), (400, 0.4), (0, 0), ("unavailable", None), ("", None)],
    )
    def test_a_trial_says_how_long_its_conversation_took(
        self, source_run, duration_ms, seconds
    ):
        fix_run = _fix_run(source_run, token_hash=hash_secret("t"))
        run = _check(fix_run)
        call = HostedHarnessExecution.no_workspace_objects.get(job=run).call_execution
        call.call_metadata = {
            "hosted_harness_receipt": {
                "sub_goals": [{"name": "refunded", "held": True}],
                "call": {"duration_ms": duration_ms},
            }
        }
        call.save(update_fields=["call_metadata"])

        [record] = check_run_status(run).records

        assert record.duration_s == seconds

    @pytest.mark.parametrize(
        ("attempt", "clamped", "expected"),
        [
            pytest.param(1, None, 1, id="degraded in its attempt"),
            pytest.param(None, None, 3, id="never degraded: as it asked"),
            pytest.param(None, {"requested": 3, "admitted": 2}, 2, id="clamped"),
        ],
    )
    def test_a_finished_run_says_the_parallelism_it_really_had(
        self, source_run, settings, attempt, clamped, expected
    ):
        settings.AGENT_FIX_CHECK_RUN_PARALLELISM = 3
        run = _check(
            _fix_run(source_run, token_hash=hash_secret("t")), keys=KEYS, trials=3
        )
        assert check_run_status(run).parallelism is None  # Still going.
        run.payload["metadata"]["parallelism_clamped"] = clamped
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            state="completed", payload=run.payload
        )
        run.refresh_from_db()
        HostedHarnessAttempt.no_workspace_objects.create(
            job=run,
            attempt_number=1,
            token_hash=hash_secret("a"),
            fence_hash=hash_secret("b"),
            expires_at=timezone.now(),
            effective_parallelism=attempt,
        )

        assert check_run_status(run).parallelism == expected

    @pytest.mark.parametrize(
        ("receipt", "status", "error", "sub_goals"),
        [
            (
                {
                    "sub_goals": [
                        {"name": "refunded", "held": False},
                        {"name": "greeted", "held": True},
                    ]
                },
                "ok",
                "",
                {"refunded": False, "greeted": True},
            ),
            (
                {
                    "sub_goals": [
                        {"name": "refunded", "held": None},
                        {"name": "greeted", "held": True},
                    ]
                },
                "error",
                "the judge decided nothing on refunded",
                {"greeted": True},
            ),
            (
                {"status": "infrastructure_error"},
                "error",
                "the trial ended infrastructure_error",
                {},
            ),
            ({}, "error", "the trial ended without a result", {}),
            (
                {
                    "status": "errored",
                    "failure": {"domain": "agent", "code": "target_agent_failed"},
                    "sub_goals": [
                        {"name": "refunded", "held": None},
                        {"name": "greeted", "held": True},
                    ],
                },
                "ok",
                "",
                {"refunded": False, "greeted": True},
            ),
            (
                {
                    "status": "errored",
                    "failure": {"domain": "infrastructure"},
                    "sub_goals": [{"name": "refunded", "held": None}],
                },
                "error",
                "the trial ended errored",
                {},
            ),
        ],
        ids=[
            "judged",
            "undecided",
            "no-sub-goals",
            "empty",
            "agent-broke-it",
            "infrastructure-broke-it",
        ],
    )
    def test_a_trial_is_ok_only_when_every_sub_goal_was_judged(
        self, receipt, status, error, sub_goals
    ):
        record = _record("refund-key", 2, receipt, "user: hi")

        assert (record.status, record.error, record.sub_goals) == (
            status,
            error,
            sub_goals,
        )
        assert (record.scenario_key, record.trial, record.transcript) == (
            "refund-key",
            2,
            "user: hi",
        )

    def test_reads_finished_trials_with_their_transcripts(self, source_run):
        fix_run = _fix_run(source_run)
        run = _check(fix_run, trials=2)
        # The second trial has no receipt yet.
        judged, _ = sorted(_executions(run), key=lambda one: one.trial_index)
        _receipt(judged.call_execution, KEYS[0], {"refunded": True})
        for at, role, text in (
            (2, "assistant", "a" * TRANSCRIPT_CHARS),
            (1, "user", "hi"),
        ):
            CallTranscript.objects.create(
                call_execution=judged.call_execution,
                speaker_role=role,
                content=text,
                start_time_ms=at,
            )

        status = check_run_status(run)

        assert (status.total, status.finished) == (2, False)
        [record] = status.records
        assert (record.trial, record.status, record.reasons) == (
            judged.trial_index,
            "ok",
            {"refunded": "refunded?"},
        )
        # While the run goes the engine only counts records: no transcripts yet.
        assert record.transcript == ""

        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            state="completed"
        )
        run.refresh_from_db()
        ended = check_run_status(run)
        assert ended.finished is True
        assert ended.records[0].transcript.startswith("user: hi\nassistant: aaa")
        assert len(ended.records[0].transcript) == TRANSCRIPT_CHARS
        assert ended.failure is None

    @pytest.mark.parametrize(
        ("failure", "owner"),
        [
            (
                {"domain": "environment", "code": "credential_unavailable"},
                FailureOwner.USER,
            ),
            (
                {"domain": "platform_sync", "code": "usage_exhausted"},
                FailureOwner.USER,
            ),
            (
                {"domain": "platform_sync", "code": "usage_check_failed"},
                FailureOwner.OURS,
            ),
            ({"domain": "infrastructure", "code": "call_failed"}, FailureOwner.OURS),
            ({"domain": "simulator", "code": "setup_crashed"}, FailureOwner.OURS),
        ],
        ids=[
            "environment",
            "plan-limit",
            "usage-check-down",
            "infrastructure",
            "simulator",
        ],
    )
    def test_a_failure_is_the_users_only_for_their_environment_or_plan(
        self, failure, owner
    ):
        assert check_failure({**failure, "message": "m"}).owner == owner
        assert check_failure(None) is None

    @pytest.mark.parametrize(
        ("cause", "detail", "owner"),
        [
            (
                "chat_target_timeout",
                "chat_target_failed: HTTPCallFailure: The read operation timed out",
                FailureOwner.OURS,
            ),
            (
                "chat_target_timeout",
                "chat_target_failed: ReadTimeout: ",
                FailureOwner.OURS,
            ),
            (
                "chat_target_timeout",
                "chat_target_failed: ReadTimeout: timed out",
                FailureOwner.OURS,
            ),
            (
                "chat_target_refused",
                "chat_target_failed: ConnectTimeout: timed out",
                FailureOwner.USER,
            ),
            (
                "dependency_not_ready_in_time",
                "depends_on/depends_on_timeout (agent): agent: started_check did not "
                "pass within 180.0s; last output",
                FailureOwner.OURS,
            ),
            (
                "agent_failed",
                "chat_target_failed: HTTPCallFailure: Completed tool evidence "
                "collection failed: invalid or duplicate tool event identity",
                FailureOwner.USER,
            ),
            (
                "agent_failed",
                "chat_target_failed: HTTPCallFailure: Error code: 400 - Function call "
                "is missing a thought_signature in functionCall parts.",
                FailureOwner.USER,
            ),
            (
                "chat_target_refused",
                "chat_target_failed: HTTPCallFailure: [Errno 111] Connection refused",
                FailureOwner.USER,
            ),
            (
                "chat_target_refused",
                "chat_target_failed: HTTPCallFailure: [Errno 110] Connection timed out",
                FailureOwner.USER,
            ),
            (
                "unknown",
                "BundleAuthorError: target_runtime_configuration_missing: "
                "environment:LIVEKIT_URL",
                FailureOwner.USER,
            ),
        ],
        ids=[
            "chat-timed-out",
            "chat-timeout-error",
            "agent-slow-to-reply",
            "agent-never-accepted",
            "agent-slow-to-start",
            "duplicate-tool-ids",
            "agent-model-refused",
            "agent-gone",
            "agent-never-accepted-wrapped",
            "setup-missing",
        ],
    )
    def test_a_certification_that_ran_out_of_time_is_ours(self, cause, detail, owner):
        failure = {
            "domain": "environment",
            "code": "authoring_runtime_validation_failed",
            "cause": cause,
            "message": "Generated environment failed real-runtime validation after "
            f"bounded repair: {detail}",
        }

        assert check_failure(failure).owner == owner
        # The message alone (with an agent or unknown cause) never moves ownership to us.
        assert check_failure({**failure, "cause": "unknown"}).owner == FailureOwner.USER
        # The same cause on another of the environment's failures stays the user's.
        assert (
            check_failure({**failure, "code": "provider_credentials_invalid"}).owner
            == FailureOwner.USER
        )

    def test_egress_blocked_is_owned_by_the_user_and_names_validated_hosts(self):
        failure = {
            "domain": "agent",
            "stage": "running",
            "code": "egress_blocked",
            "message": "raw guest secret (not in allowed egress hosts)",
            "details": {"blocked_hosts": ["api.stripe.com", "not a host"]},
        }
        receipt = {"status": "errored", "failure": failure}
        record = _record("refund-key", 2, receipt, "")
        attributed = record.failure

        assert record.status == "error"
        assert attributed == check_failure(failure)
        assert attributed is not None
        assert attributed.owner == FailureOwner.USER
        assert attributed.code == "egress_blocked"
        assert "api.stripe.com" in attributed.message
        assert (
            "Additional egress domains (security.allowed_egress_domains)"
            in attributed.message
        )
        assert "raw guest secret" not in attributed.message
        assert "not a host" not in attributed.message

    def test_a_failed_run_and_its_errored_trials_say_who_can_fix_them(self, source_run):
        fix_run = _fix_run(source_run)
        run = _check(fix_run, trials=2)
        broke, errored = sorted(_executions(run), key=lambda one: one.trial_index)
        for execution, failure in (
            (broke, {"domain": "agent", "code": "target_agent_failed"}),
            (errored, {"domain": "platform_sync", "code": "usage_exhausted"}),
        ):
            execution.call_execution.call_metadata = {
                "hosted_harness_receipt": {"status": "errored", "failure": failure}
            }
            execution.call_execution.save(update_fields=["call_metadata"])
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            state="failed",
            failure={
                "domain": "environment",
                "code": "credential_unavailable",
                "message": "the agent's API key was rejected",
            },
        )
        run.refresh_from_db()

        status = check_run_status(run)

        assert status.failure.model_dump(mode="json") == {
            "owner": "user",
            "code": "credential_unavailable",
            "message": "the agent's API key was rejected",
        }
        by_trial = {record.trial: record.failure for record in status.records}
        # The agent's own failure is its behaviour, judged by the verdict: no excuse.
        assert by_trial[broke.trial_index] is None
        assert by_trial[errored.trial_index].owner == FailureOwner.USER

    def test_many_trials_cost_no_more_queries_than_one(
        self, source_run, django_assert_num_queries
    ):
        run = _check(_fix_run(source_run), keys=KEYS, trials=5)
        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            _receipt(execution.call_execution, key, {"refunded": True})
            CallTranscript.objects.create(
                call_execution=execution.call_execution,
                speaker_role="user",
                content=key,
            )
        # A finished run, so the transcripts, its fix's request (whether its agent is
        # traced) and its last attempt are read too.
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            state="completed"
        )
        run.refresh_from_db()

        # One more: what the fix has committed, which the engine's budget follows.
        with django_assert_num_queries(5):
            status = check_run_status(run)

        assert len(status.records) == status.total == 10


# The engine's reading of a transcript line (rejection.mjs): "<role>: <text>"; a line
# without a role continues the message before it.
ENGINE_ROLE_LINE = re.compile(
    r"^(user|assistant|system|tool_calls|tool_call_result|unknown): ?(.*)$"
)


def _engine_messages(transcript):
    messages = []
    for text in transcript.split("\n"):
        if match := ENGINE_ROLE_LINE.match(text):
            messages.append([match[1], match[2]])
        else:
            assert messages, f"the first line has no role: {text!r}"
            messages[-1][1] += f"\n{text}"
    return [tuple(one) for one in messages]


def _chat(call, *rows):
    """Store a chat trial's rows as hosted ingestion does, one at a time: (role, items) or
    (role, items, tool_calls)."""
    run_test = call.test_execution.run_test
    return [
        ChatMessageModel.no_workspace_objects.create(
            call_execution=call,
            role=role,
            content=items,
            messages=[str(item.get("content") or "") for item in items],
            tool_calls=calls[0] if calls else [],
            session_id=f"alk-chat-{call.id}",
            organization=run_test.organization,
            workspace=run_test.workspace,
        )
        for role, items, *calls in rows
    ]


def _finished_trials(source_run, trials=1, *, traced=False):
    """A finished check run's calls, of a fix whose source run exported the agent's model
    calls when ``traced``."""
    fix_run = _fix_run(source_run)
    if traced:
        fix_run.request = {
            **fix_run.request,
            "observes_models": True,
            "meters_agent_cost": True,
        }
        fix_run.save(update_fields=["request"])
    run = _check(fix_run, trials=trials)
    executions = sorted(_executions(run), key=lambda one: one.trial_index)
    for execution in executions:
        _receipt(execution.call_execution, KEYS[0], {"refunded": True})
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(state="completed")
    run.refresh_from_db()
    return run, [execution.call_execution for execution in executions]


LOOKUP = {
    "id": "call-1",
    "type": "function",
    "function": {"name": "lookup", "arguments": '{"order": 7}'},
}


class TestChatTranscripts:
    def test_a_chat_trial_reads_as_role_lines_in_order(self, source_run):
        run, [call] = _finished_trials(source_run)
        _chat(
            call,
            ("user", [{"role": "user", "content": "hi"}]),
            ("assistant", [{"role": "assistant", "content": "hello\nhow can I help"}]),
        )
        # One exchange's rows share a time; its agent row was stored first here.
        answer, ask = _chat(
            call,
            (
                "assistant",
                [
                    {
                        "role": "assistant",
                        "content": "checking",
                        "tool_calls": [LOOKUP],
                    },
                    {
                        "role": "assistant",
                        "kind": "tool_call_result",
                        "content": "paid",
                    },
                    {"role": "assistant", "content": "refunded"},
                ],
            ),
            ("user", [{"role": "user", "content": "refund order 7"}]),
        )
        ChatMessageModel.no_workspace_objects.filter(id__in=[answer.id, ask.id]).update(
            created_at=timezone.now()
        )

        [record] = check_run_status(run).records

        assert record.transcript == (
            "user: hi\n"
            "assistant: hello\n"
            "how can I help\n"
            "user: refund order 7\n"
            "assistant: checking\n"
            'tool_calls: [{"name":"lookup","arguments":{"order":7}}]\n'
            "tool_call_result: paid\n"
            "assistant: refunded"
        )

    def test_a_tool_row_reads_as_a_tool_call_result(self, source_run):
        run, [call] = _finished_trials(source_run)
        _chat(
            call,
            ("assistant", [{"content": "let me look"}], [LOOKUP]),
            ("tool", [{"content": "order 7: paid"}]),
            ("assistant", [{"kind": "tool_calls", "content": 'refund({"order": 7})'}]),
        )

        [record] = check_run_status(run).records

        assert record.transcript == (
            "assistant: let me look\n"
            'tool_calls: [{"name":"lookup","arguments":{"order":7}}]\n'
            "tool_call_result: order 7: paid\n"
            'tool_calls: refund({"order": 7})'
        )

    def test_a_voice_trial_still_reads_its_call_transcript(self, source_run):
        run, [voice, chat] = _finished_trials(source_run, trials=2)
        CallTranscript.objects.create(
            call_execution=voice, speaker_role="user", content="spoken"
        )
        for call in (voice, chat):
            _chat(call, ("user", [{"content": "typed"}]))

        by_trial = {one.trial: one.transcript for one in check_run_status(run).records}

        assert sorted(by_trial.values()) == ["user: spoken", "user: typed"]
        voice_trial = HostedHarnessExecution.no_workspace_objects.get(
            call_execution=voice
        ).trial_index
        assert by_trial[voice_trial] == "user: spoken"

    def test_a_chat_transcript_keeps_the_cap(self, source_run):
        run, [call] = _finished_trials(source_run)
        _chat(
            call,
            ("user", [{"content": "hi"}]),
            ("assistant", [{"content": "a" * TRANSCRIPT_CHARS}]),
        )

        [record] = check_run_status(run).records

        assert record.transcript.startswith("user: hi\nassistant: aaa")
        assert len(record.transcript) == TRANSCRIPT_CHARS

    def test_every_line_reads_with_the_engines_parser(self, source_run):
        run, [call] = _finished_trials(source_run)
        _chat(
            call,
            ("user", [{"content": "hi"}]),
            (
                "assistant",
                [
                    {"content": "two\nlines", "tool_calls": [LOOKUP]},
                    {"kind": "tool_call_result", "content": "paid\nin full"},
                ],
            ),
            ("tool", [{"content": "done"}]),
        )

        [record] = check_run_status(run).records

        assert _engine_messages(record.transcript) == [
            ("user", "hi"),
            ("assistant", "two\nlines"),
            ("tool_calls", '[{"name":"lookup","arguments":{"order":7}}]'),
            ("tool_call_result", "paid\nin full"),
            ("tool_call_result", "done"),
        ]

    def test_many_chat_trials_read_their_messages_in_one_query(
        self, source_run, django_assert_num_queries
    ):
        run, calls = _finished_trials(source_run, trials=5)
        for call in calls:
            _chat(
                call, ("user", [{"content": "hi"}]), ("assistant", [{"content": "ok"}])
            )

        # The executions, the last attempt, the call transcripts, the chat rows, the
        # fix's request and what the fix has committed.
        with django_assert_num_queries(6):
            status = check_run_status(run)

        assert {one.transcript for one in status.records} == {"user: hi\nassistant: ok"}


class TestBrief:
    def test_lists_the_failed_runs_suite_and_the_request(
        self, environment, source_run, user
    ):
        _move_default_suite(environment, user)
        fix_run = _fix_run(source_run)

        brief = engine_brief(fix_run)

        assert [one.key for one in brief.inventory] == KEYS
        assert brief.request == FixRequest.model_validate(fix_run.request)
        assert (
            brief.base_agent_version_id,
            brief.last_attempt,
            brief.committed_usd,
        ) == (str(fix_run.base_agent_version_id), 0, 0.0)
        assert (
            brief.deadline_at
            == (fix_run.started_at + timedelta(minutes=30)).isoformat()
        )

    def test_names_the_environment_as_the_user_sees_it(self, source_run):
        from simulate.services.harness_environment import environment_name

        fix_run = _fix_run(source_run)

        assert engine_brief(fix_run).environment_name == environment_name(
            fix_run.environment
        )

    def test_a_relaunch_numbers_after_the_last_candidate_and_counts_the_spend(
        self, source_run
    ):
        fix_run = _fix_run(source_run, token_hash=hash_secret("t"))
        _candidate(fix_run, attempt=1)
        _candidate(fix_run, attempt=103)
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            spent_usd=Decimal("1.25")
        )
        fix_run.refresh_from_db()

        brief = engine_brief(fix_run)

        assert (brief.last_attempt, brief.committed_usd) == (103, 1.25)

    def test_carries_the_source_runs_failed_trials_with_their_transcripts(
        self, source_run
    ):
        _receipts(
            source_run,
            {
                KEYS[0]: {"refunded": False, "greeted": True},
                KEYS[1]: {"refunded": True},
            },
        )
        failed = _executions(source_run).get(source_scenario__scenario_key=KEYS[0])
        for at, role, text in ((2, "assistant", "no refund"), (1, "user", "refund?")):
            CallTranscript.objects.create(
                call_execution=failed.call_execution,
                speaker_role=role,
                content=text,
                start_time_ms=at,
            )

        [record] = engine_brief(_fix_run(source_run)).source_failures

        assert (record.scenario_key, record.trial) == (KEYS[0], failed.trial_index)
        assert record.sub_goals == {"refunded": False, "greeted": True}
        assert record.reasons["refunded"] == "refunded?"
        assert record.transcript == "user: refund?\nassistant: no refund"

    def test_never_carries_a_held_back_target(self, source_run):
        _receipts(
            source_run, {KEYS[0]: {"refunded": False}, KEYS[1]: {"greeted": False}}
        )
        fix_run = _fix_run(source_run)
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            request={
                **fix_run.request,
                "target_scenario_keys": KEYS,
                "held_back_scenario_keys": [KEYS[0]],
            }
        )
        fix_run.refresh_from_db()

        brief = engine_brief(fix_run)

        assert [one.scenario_key for one in brief.source_failures] == [KEYS[1]]

    def test_carries_a_scenarios_first_judged_failed_trial_only(self, environment):
        # The engine reads one judged trial per scenario, a failing one first.
        run = _run(environment, keys=[KEYS[0]], key="three-trials", trials=3)
        passed, unjudged, failed = sorted(
            _executions(run), key=lambda one: one.trial_index
        )
        for execution, held in (
            (passed, {"refunded": True}),
            (unjudged, {"refunded": False, "greeted": None}),
            (failed, {"refunded": False}),
        ):
            _receipt(execution.call_execution, KEYS[0], held)

        brief = engine_brief(_fix_run(run))

        assert [(one.trial, one.status) for one in brief.source_failures] == [
            (failed.trial_index, "ok")
        ]

    def test_a_fix_with_no_failed_searched_trial_carries_none(self, source_run):
        fix_run = _fix_run(source_run)
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            request={**fix_run.request, "target_scenario_keys": [KEYS[1]]}
        )
        fix_run.refresh_from_db()

        assert engine_brief(fix_run).source_failures == []


class TestReport:
    def test_a_report_leaves_the_metered_spend_alone(self, source_run):
        # Only the model proxy writes spend; the engine's own figure is not trusted.
        fix_run = _fix_run(source_run, spent_usd=Decimal("2"))

        reported = engine.apply_report(fix_run, EngineReport(stage="coding"))

        assert (reported.spent_usd, reported.stage, reported.state) == (
            Decimal("2"),
            "coding",
            State.RUNNING,
        )
        assert reported.heartbeat_at is not None

    def test_updates_this_fixs_candidates_only(self, source_run):
        fix_run = _fix_run(source_run)
        other = _fix_run(source_run, state=State.READY)
        mine, theirs = (
            AgentFixCandidate.no_workspace_objects.create(
                fix_run=owner,
                attempt=1,
                agent_version_id=owner.base_agent_version_id,
                patch_object_key="k",
            )
            for owner in (fix_run, other)
        )
        verdict = CandidateVerdict(
            accepted=False,
            reason="held-back regressed",
            target_pass_rate=(0.2, 0.6),
            must_pass_within_noise=["patel-clinic-days: patel_days_told"],
        )

        engine.apply_report(
            fix_run,
            EngineReport(
                stage="judging",
                candidates=[
                    CandidateUpdate(
                        candidate_id=str(mine.id), outcome="rejected", verdict=verdict
                    ),
                    CandidateUpdate(candidate_id=str(theirs.id), outcome="winner"),
                ],
            ),
        )

        mine.refresh_from_db()
        theirs.refresh_from_db()
        assert (mine.outcome, mine.verdict) == (
            Outcome.REJECTED,
            verdict.model_dump(mode="json"),
        )
        assert (theirs.outcome, theirs.verdict) == (Outcome.PENDING, None)

    @pytest.mark.parametrize(
        ("ending", "state"),
        [
            (Ending.READY, State.READY),
            (Ending.NO_IMPROVEMENT, State.NO_IMPROVEMENT),
            (Ending.NOT_REPRODUCED, State.NOT_REPRODUCED),
            (Ending.OUT_OF_BUDGET, State.OUT_OF_BUDGET),
            (Ending.OUT_OF_TIME, State.OUT_OF_TIME),
            (Ending.FAILED, State.FAILED),
        ],
    )
    def test_an_ending_closes_the_fix_in_its_state(self, source_run, ending, state):
        fix_run = _fix_run(source_run, token_hash=hash_secret("t"))

        closed = engine.apply_report(
            fix_run,
            EngineReport(stage="done", ending=ending, summary="why"),
        )

        closed.refresh_from_db()
        assert closed.state == state
        assert closed.token_hash == ""
        assert closed.finished_at is not None
        assert closed.report["summary"] == "why"
        assert "candidates" not in closed.report
        # Only a failure carries a failure, so the read never shows the engine's error as one.
        assert (closed.failure or {}).get("code") == (
            "fix_engine_failed" if ending == Ending.FAILED else None
        )
        # A report after the ending is refused: the engine exits.
        assert _refusal(engine.apply_report, closed, EngineReport(stage="late")) == (
            "fix_run_not_running",
            409,
        )

    @pytest.mark.parametrize(
        ("failure", "expected"),
        [
            (
                CheckFailure(
                    owner=FailureOwner.USER,
                    code="usage_limit",
                    message="AI credits are paused by your budget",
                ),
                {
                    "code": "usage_limit",
                    "message": "AI credits are paused by your budget",
                },
            ),
            (
                CheckFailure(
                    owner=FailureOwner.OURS,
                    code="model_unavailable",
                    message='404 {"error": "model not found"}',
                ),
                {
                    "code": "fix_engine_failed",
                    "message": "the engine hit an error it could not recover from",
                },
            ),
        ],
        ids=["the-users", "ours"],
    )
    def test_a_failure_says_what_to_fix_only_when_the_user_can(
        self, source_run, failure, expected
    ):
        fix_run = _fix_run(source_run, token_hash=hash_secret("t"))

        closed = engine.apply_report(
            fix_run,
            EngineReport(
                stage="done", ending=Ending.FAILED, summary="raw", failure=failure
            ),
        )

        assert closed.failure == expected

    def test_an_ending_rejects_the_candidates_no_report_names_any_more(
        self, source_run
    ):
        fix_run = _fix_run(source_run, token_hash=hash_secret("t"))
        # Attempt 1 belongs to a launch that died; attempt 101 to the one now ending.
        lost, named = _candidate(fix_run, attempt=1), _candidate(fix_run, attempt=101)

        engine.apply_report(
            fix_run,
            EngineReport(
                stage="done",
                ending=Ending.NO_IMPROVEMENT,
                candidates=[
                    CandidateUpdate(candidate_id=named.id, outcome=Outcome.FINALIST)
                ],
            ),
        )

        lost.refresh_from_db()
        named.refresh_from_db()
        assert (lost.outcome, named.outcome) == (Outcome.REJECTED, Outcome.FINALIST)


class TestClose:
    def test_closing_cancels_open_check_runs_and_sets_aside_unproven_candidates(
        self, source_run, temporal
    ):
        fix_run = _fix_run(source_run)
        candidates = {
            outcome: _candidate(fix_run, attempt)
            for attempt, outcome in enumerate(Outcome, 1)
        }
        open_run, finished_run = _check(fix_run), _check(fix_run, label="done")
        HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
            state="completed"
        )

        engine.apply_report(
            fix_run,
            EngineReport(
                stage="done",
                ending=Ending.READY,
                candidates=[
                    CandidateUpdate(candidate_id=str(candidates[one].id), outcome=one)
                    for one in (Outcome.REJECTED, Outcome.FINALIST)
                ],
                winner_candidate_id=str(candidates[Outcome.WINNER].id),
            ),
        )

        open_run.refresh_from_db()
        finished_run.refresh_from_db()
        assert (open_run.state, open_run.cancel_reason) == (
            "cleaning_up",
            "fix_ended",
        )
        assert finished_run.state == "completed"
        temporal.cancel_run.assert_called_once_with(str(open_run.id))
        assert {
            outcome: (
                AgentFixCandidate.no_workspace_objects.get(id=one.id).outcome,
                _runtime(one.agent_version_id).preflight_status,
            )
            for outcome, one in candidates.items()
        } == {
            # Named by no report at the ending: it lost.
            Outcome.PENDING: (Outcome.REJECTED, "discarded"),
            Outcome.REJECTED: (Outcome.REJECTED, "discarded"),
            Outcome.FINALIST: (Outcome.FINALIST, "passed"),
            Outcome.WINNER: (Outcome.WINNER, "passed"),
        }

    def test_closing_twice_keeps_the_first_ending(self, source_run, temporal):
        fix_run = _fix_run(source_run)
        _check(fix_run)
        first = close_fix_run(fix_run.id, State.STOPPED)

        again = close_fix_run(
            fix_run.id, State.FAILED, failure={"code": "late", "message": "m"}
        )

        assert (again.state, again.finished_at, again.failure) == (
            State.STOPPED,
            first.finished_at,
            None,
        )
        # The cleanup runs again and is safe to repeat.
        assert temporal.cancel_run.call_count == 2

    def test_a_close_that_failed_halfway_finishes_on_the_next(self, source_run):
        fix_run = _fix_run(source_run)
        open_run = _check(fix_run)
        with patch(
            "simulate.services.agent_fix_runs.request_cancellation",
            side_effect=RuntimeError("database hiccup"),
        ):
            with pytest.raises(RuntimeError):
                close_fix_run(fix_run.id, State.STOPPED)

        close_fix_run(fix_run.id, State.FAILED)

        open_run.refresh_from_db()
        assert open_run.cancel_reason == "fix_ended"
        assert (
            AgentFixRun.no_workspace_objects.get(id=fix_run.id).state == State.STOPPED
        )

    def test_a_cancel_that_fails_does_not_stop_the_close(
        self, source_run, temporal, monkeypatch
    ):
        fix_run = _fix_run(source_run)
        open_run = _check(fix_run)
        temporal.cancel_run.side_effect = RuntimeError("temporal is down")

        def _gateway_cancel_fails(*_args, **_kwargs):
            raise RuntimeError("gateway is down")

        monkeypatch.setattr(
            "simulate.services.agent_fix_runs.HostedHarnessGateway.cancel",
            _gateway_cancel_fails,
        )

        closed = close_fix_run(
            fix_run.id,
            State.FAILED,
            failure={"code": "fix_engine_died", "message": "m"},
        )

        open_run.refresh_from_db()
        assert (closed.state, closed.failure["code"]) == (
            State.FAILED,
            "fix_engine_died",
        )
        assert open_run.state == "cleaning_up"


class TestStop:
    def test_a_running_fix_stops_and_its_workflow_is_signalled_on_commit(
        self, source_run, temporal, django_capture_on_commit_callbacks
    ):
        fix_run = _fix_run(source_run)

        with django_capture_on_commit_callbacks(execute=True):
            stopped = request_stop(fix_run)
            temporal.cancel.assert_not_called()

        assert stopped.state == State.STOPPING
        temporal.cancel.assert_called_once_with(str(fix_run.id))

    def test_without_a_workflow_to_signal_the_fix_is_closed_here(
        self, source_run, temporal, django_capture_on_commit_callbacks
    ):
        temporal.cancel.side_effect = RuntimeError("workflow not found")
        fix_run = _fix_run(source_run)

        with django_capture_on_commit_callbacks(execute=True):
            request_stop(fix_run)

        fix_run.refresh_from_db()
        assert fix_run.state == State.STOPPED

    def test_an_ended_fix_is_left_as_it_is(
        self, source_run, temporal, django_capture_on_commit_callbacks
    ):
        fix_run = _fix_run(source_run, state=State.READY)

        with django_capture_on_commit_callbacks(execute=True):
            assert request_stop(fix_run).state == State.READY

        temporal.cancel.assert_not_called()

    @pytest.mark.parametrize("state", [State.QUEUED, State.RUNNING])
    def test_deleting_the_environment_stops_its_active_fix(
        self, source_run, temporal, django_capture_on_commit_callbacks, state
    ):
        from simulate.services.hosted_harness import delete_environment

        fix_run = _fix_run(source_run, state=state)

        with (
            patch("simulate.temporal.client.cancel_hosted_harness_gateway_workflow"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            delete_environment(source_run.environment)

        fix_run.refresh_from_db()
        assert fix_run.state == State.STOPPING
        temporal.cancel.assert_called_once_with(str(fix_run.id))

    def test_deleting_the_environment_leaves_an_ended_fix_as_it_is(
        self, source_run, temporal, django_capture_on_commit_callbacks
    ):
        from simulate.services.hosted_harness import delete_environment

        fix_run = _fix_run(source_run, state=State.READY)

        with (
            patch("simulate.temporal.client.cancel_hosted_harness_gateway_workflow"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            delete_environment(source_run.environment)

        fix_run.refresh_from_db()
        assert fix_run.state == State.READY
        temporal.cancel.assert_not_called()

    def test_a_refused_delete_leaves_an_active_fix_running(
        self, source_run, temporal, django_capture_on_commit_callbacks
    ):
        from simulate.services.hosted_harness import delete_environment

        fix_run = _fix_run(source_run, state=State.RUNNING)

        with (
            patch(
                "simulate.services.harness_versioning.locked_versions.require_no_locked_version",
                side_effect=HostedHarnessError(
                    "environment_has_locked_version", "locked", status_code=409
                ),
            ),
            django_capture_on_commit_callbacks(execute=True),
            pytest.raises(HostedHarnessError) as refused,
        ):
            delete_environment(source_run.environment)

        assert refused.value.code == "environment_has_locked_version"
        fix_run.refresh_from_db()
        assert fix_run.state == State.RUNNING
        temporal.cancel.assert_not_called()

    def test_closing_the_stopped_fix_preserves_delete_reason_on_its_check_run(
        self, source_run, temporal, django_capture_on_commit_callbacks
    ):
        from simulate.services.hosted_harness import (
            DELETE_CANCEL_REASON,
            delete_environment,
            finish_deferred_delete,
        )

        fix_run = _fix_run(source_run, state=State.RUNNING)
        check_run = _check(fix_run)

        with (
            patch("simulate.temporal.client.cancel_hosted_harness_gateway_workflow"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            delete_environment(source_run.environment)
            close_fix_run(fix_run.id, State.STOPPED)

        check_run.refresh_from_db()
        assert check_run.cancel_reason == DELETE_CANCEL_REASON
        assert finish_deferred_delete(check_run) == ["deleted", "deleted_at"]
        assert check_run.deleted is True


class TestMakeDefault:
    def test_a_proven_candidate_becomes_the_default_once_the_fix_ended(
        self, environment, source_run, user
    ):
        # An uploaded agent: a GitHub agent changes through its repository instead.
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=source_run.agent_version_id
        ).update(source_kind="archive")
        fix_run = _fix_run(source_run)
        candidate = _candidate(fix_run)
        engine.apply_report(
            fix_run,
            EngineReport(
                stage="done",
                ending=Ending.READY,
                winner_candidate_id=str(candidate.id),
            ),
        )
        candidate.refresh_from_db()

        outcome = make_candidate_default(candidate, user=user)
        # Its pairing with the defaults validates before it moves.
        settle_validations(environment)

        environment.refresh_from_db()
        assert outcome == "validating"
        assert environment.agent_version_id == candidate.agent_version_id
        assert make_candidate_default(candidate, user=user) == "already_default"

    def _winner(self, source_run):
        """A finished fix's proven candidate, made on the source run's version."""
        fix_run = _fix_run(source_run)
        candidate = _candidate(fix_run)
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            outcome=Outcome.WINNER
        )
        close_fix_run(fix_run.id, State.READY)
        candidate.refresh_from_db()
        return candidate

    def test_a_busy_environment_refuses_the_ship_and_leaves_no_move_for_later(
        self, environment, source_run, user
    ):
        from simulate.services.harness_versioning.rebuild import (
            retry_deferred_activations,
        )

        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=source_run.agent_version_id
        ).update(source_kind="archive")
        first = self._winner(source_run)
        second = self._winner(source_run)
        # An update is adding scenarios: a move now would wait for it.
        payload = dict(environment.payload)
        payload["metadata"] = {**payload["metadata"], "scenario_extend": {"n": 1}}
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload=payload
        )

        with pytest.raises(HostedHarnessError) as refused:
            make_candidate_default(second, user=user)

        assert (refused.value.code, refused.value.status_code) == (
            "fix_environment_busy",
            409,
        )
        # Meanwhile another fix ships; the update ends and deferred moves are retried.
        payload["metadata"].pop("scenario_extend")
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload=payload
        )
        # Its pairing with the defaults validates before it moves.
        assert make_candidate_default(first, user=user) == "validating"
        settle_validations(environment)
        retry_deferred_activations(second.agent_version_id)
        environment.refresh_from_db()
        assert environment.agent_version_id == first.agent_version_id

    def test_a_fix_is_not_shipped_over_a_default_that_moved_since_its_base(
        self, environment, source_run, user
    ):
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=source_run.agent_version_id
        ).update(source_kind="archive")
        # Two fixes from the same run: shipping the second would undo the first.
        first = self._winner(source_run)
        second = self._winner(source_run)

        # Its pairing with the defaults validates before it moves.
        assert make_candidate_default(first, user=user) == "validating"
        settle_validations(environment)
        with pytest.raises(HostedHarnessError) as refused:
            make_candidate_default(second, user=user)

        assert (refused.value.code, refused.value.status_code) == (
            "fix_base_moved",
            409,
        )
        base = source_run.agent_version.version_number
        now = first.agent_version.version_number
        assert f"made on v{base}" in refused.value.message
        assert f"now v{now}" in refused.value.message
        environment.refresh_from_db()
        assert environment.agent_version_id == first.agent_version_id

    def test_a_fix_is_refused_not_failed_when_the_environment_lost_its_default(
        self, environment, source_run, user
    ):
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=source_run.agent_version_id
        ).update(source_kind="archive")
        winner = self._winner(source_run)
        # The default is SET_NULL: deleting the version leaves the environment none.
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            agent_version=None
        )

        with pytest.raises(HostedHarnessError) as refused:
            make_candidate_default(winner, user=user)

        assert (refused.value.code, refused.value.status_code) == (
            "fix_base_moved",
            409,
        )
        assert "no default version any more" in refused.value.message

    @pytest.mark.parametrize(
        ("state", "outcome", "refusal"),
        [
            (State.RUNNING, Outcome.WINNER, ("fix_run_active", 409)),
            (State.STOPPING, Outcome.FINALIST, ("fix_run_active", 409)),
            (State.READY, Outcome.PENDING, ("fix_candidate_not_proven", 422)),
            (State.READY, Outcome.REJECTED, ("fix_candidate_not_proven", 422)),
            (State.READY, Outcome.FINALIST, ("fix_candidate_not_proven", 422)),
        ],
    )
    def test_refuses_an_unproven_candidate_or_a_fix_still_running(
        self, environment, source_run, user, state, outcome, refusal
    ):
        fix_run = _fix_run(source_run, state=state)
        candidate = AgentFixCandidate.no_workspace_objects.create(
            fix_run=fix_run,
            attempt=1,
            agent_version_id=fix_run.base_agent_version_id,
            patch_object_key="k",
            outcome=outcome,
        )
        default = environment.agent_version_id

        assert _refusal(make_candidate_default, candidate, user=user) == refusal
        environment.refresh_from_db()
        assert environment.agent_version_id == default


def test_the_base_source_is_fetched_once_per_fix(source_run):
    fix_run = _fix_run(source_run)
    body = _tree()
    with patch("simulate.services.agent_fix_agents.HostedSourceAcquirer") as acquirer:
        acquirer.return_value.acquire.return_value = (body, "abc123")
        first = engine.source_archive(fix_run)
        again = engine.source_archive(fix_run)

    assert first == again == body
    assert acquirer.return_value.acquire.call_count == 1


# The spans a traced agent exported, as the run reader returns them for one run.
TRACED = "simulate.selectors.agent_fix.run_usage"


def _usage(by_call):
    """``run_usage`` for runs whose calls exported ``by_call``; None for an untraced agent."""
    return lambda execution: by_call


class TestMeasuredConversations:
    def test_a_finished_run_s_records_carry_each_call_s_models_spans_and_cost(
        self, source_run
    ):
        run, [priced, unpriced, silent] = _finished_trials(
            source_run, trials=3, traced=True
        )
        usage = {
            str(priced.id): CallUsage(models=["m1", "m2"], llm_spans=3, cost_usd=0.03),
            str(unpriced.id): CallUsage(
                models=["m1"], llm_spans=1, cost_usd=None, unpriced_models=["m1"]
            ),
            str(silent.id): CallUsage(
                models=[], llm_spans=0, cost_usd=None, partial=True
            ),
        }

        with patch(TRACED, _usage(usage)):
            status = check_run_status(run)

        assert [
            (
                one.models,
                one.spans_seen,
                one.agent_cost_usd,
                one.unpriced_models,
                one.instrumentation_partial,
            )
            for one in sorted(status.records, key=lambda one: one.trial)
        ] == [
            (["m1", "m2"], 3, 0.03, [], False),
            (["m1"], 1, None, ["m1"], False),
            ([], 0, None, [], True),
        ]
        assert status.usage_unreadable is False

    def test_a_run_still_going_reads_no_span(self, source_run):
        run, [call] = _finished_trials(source_run, traced=True)
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(state="running")
        run.refresh_from_db()

        with patch(TRACED) as read:
            [record] = check_run_status(run).records

        read.assert_not_called()
        assert (record.spans_seen, record.agent_cost_usd) == (0, None)

    def test_an_untraced_fix_reads_no_span(self, source_run):
        run, [call] = _finished_trials(source_run)

        with patch(TRACED) as read:
            [record] = check_run_status(run).records

        read.assert_not_called()
        assert (record.models, record.spans_seen) == ([], 0)

    def test_a_span_read_that_fails_says_so_so_the_engine_never_reads_it_untraced(
        self, source_run
    ):
        run, [call] = _finished_trials(source_run, traced=True)

        with patch(TRACED, side_effect=TrajectDbError("down")):
            status = check_run_status(run)

        assert status.usage_unreadable is True
        [record] = status.records
        assert (record.models, record.spans_seen, record.agent_cost_usd) == (
            [],
            0,
            None,
        )

    def test_a_chat_s_reply_latency_is_its_median_reply_after_a_user_turn(
        self, source_run
    ):
        run, [call] = _finished_trials(source_run)
        CallExecution.objects.filter(id=call.id).update(
            simulation_call_type=CallExecution.SimulationCallType.TEXT
        )
        call.refresh_from_db()
        # A transcript as the hosted harness reports one, stored by its ingestion:
        # every row gets its own created_at.
        _store_alk_chat_messages(
            call,
            [
                # The agent's greeting answers no user turn.
                {"speaker_role": "assistant", "content": "Hi!", "start_time_ms": 0},
                {
                    "speaker_role": "user",
                    "content": "Book a visit",
                    "start_time_ms": 1200,
                },
                # A tool call before the answer is time the user still waits.
                {
                    "speaker_role": "tool_calls",
                    "content": "find_slot",
                    "start_time_ms": 3050,
                },
                {
                    "speaker_role": "assistant",
                    "content": "Tuesday 10?",
                    "start_time_ms": 3400,
                },
                {"speaker_role": "user", "content": "Yes", "start_time_ms": 6000},
                {
                    "speaker_role": "assistant",
                    "content": "Booked.",
                    "start_time_ms": 8200,
                },
                {"speaker_role": "user", "content": "Thanks", "start_time_ms": 10000},
                {"speaker_role": "assistant", "content": "Bye", "start_time_ms": 10900},
                # A last turn the agent never answered.
                {
                    "speaker_role": "user",
                    "content": "One more thing",
                    "start_time_ms": 15000,
                },
            ],
        )
        stored = ChatMessageModel.no_workspace_objects.filter(call_execution=call)
        assert stored.values("created_at").distinct().count() == stored.count() == 8

        [record] = check_run_status(run).records

        # Replies of 2200 (the text after the tool call, not the call), 2200 and 900 ms.
        assert record.reply_latency_ms == 2200

    def test_an_untimed_question_does_not_hide_the_preceding_reply(self, source_run):
        run, [call] = _finished_trials(source_run)
        start = timezone.now()
        CallExecution.objects.filter(pk=call.pk).update(
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            started_at=start,
            ended_at=start + timedelta(seconds=10),
        )
        call.refresh_from_db()
        _store_alk_chat_messages(
            call,
            [
                {"speaker_role": "user", "content": "first?", "start_time_ms": 0},
                {"speaker_role": "assistant", "content": "one", "start_time_ms": 1000},
                {"speaker_role": "user", "content": "second?"},
                {"speaker_role": "assistant", "content": "two", "start_time_ms": 8000},
            ],
        )
        # The untimed question shares the first reply's stored time. Choose IDs
        # that sort the question first so this cannot pass by chance.
        tied = call.chat_messages.filter(created_at=start + timedelta(seconds=1))
        assert tied.filter(receipt_ordinal=1).update(id=UUID(int=2)) == 1
        assert tied.filter(receipt_ordinal=2).update(id=UUID(int=1)) == 1

        [record] = check_run_status(run).records
        assert record.reply_latency_ms == 1000
        assert record.transcript.splitlines() == [
            "user: first?",
            "assistant: one",
            "user: second?",
            "assistant: two",
        ]

    def test_reply_latency_uses_delivery_time_beyond_the_call_window(
        self, source_run, auth_client
    ):
        run, [call] = _finished_trials(source_run)
        start = timezone.now()
        CallExecution.objects.filter(pk=call.pk).update(
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            started_at=start,
            ended_at=start + timedelta(seconds=10),
        )
        call.refresh_from_db()
        _store_alk_chat_messages(
            call,
            [
                {"speaker_role": "user", "content": "Ready?", "start_time_ms": 9000},
                {"speaker_role": "assistant", "content": "Yes", "start_time_ms": 11000},
            ],
        )
        response = auth_client.get(f"/simulate/v3/call-executions/{call.pk}/")
        assert response.status_code == 200, response.content
        detail = response.json()
        transcript = detail.get("result", detail)["transcript"]
        assert [row["start_time_ms"] for row in transcript] == [9000, 10000]
        [record] = check_run_status(run).records
        assert record.reply_latency_ms == 2000

    def test_a_voice_call_s_reply_latency_is_its_agent_s_average(self, source_run):
        run, [call] = _finished_trials(source_run)
        CallExecution.objects.filter(id=call.id).update(
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            avg_agent_latency_ms=820,
        )

        [record] = check_run_status(run).records

        assert record.reply_latency_ms == 820


class TestLaunchConstraints:
    def _source_usage(self, source_run, by_call):
        calls = [one.call_execution_id for one in _executions(source_run)]
        return {str(call): usage for call, usage in zip(calls, by_call, strict=False)}

    def test_the_form_allows_the_models_the_run_s_spans_show(self, source_run):
        usage = self._source_usage(
            source_run,
            [
                CallUsage(
                    models=["vertex_ai/gemini-3.8-flash"], llm_spans=2, cost_usd=0.01
                ),
                CallUsage(
                    models=["gpt-5-mini", "vertex_ai/gemini-3.8-flash"],
                    llm_spans=1,
                    cost_usd=0.0,
                ),
            ],
        )
        with patch(TRACED, _usage(usage)):
            defaults = launch_options(source_run).defaults

        assert (
            defaults.allowed_models,
            defaults.agent_cost_metered,
            defaults.reply_latency_margin_pct,
            defaults.cost_margin_pct,
        ) == (["gpt-5-mini", "vertex_ai/gemini-3.8-flash"], True, 25, 25)

    def test_an_untraced_agent_s_form_allows_no_model(self, source_run):
        with patch(TRACED, _usage(None)):
            defaults = launch_options(source_run).defaults

        assert (defaults.allowed_models, defaults.agent_cost_metered) == ([], False)

    def test_a_form_whose_spans_name_no_model_still_says_their_cost_is_measured(
        self, source_run
    ):
        usage = self._source_usage(
            source_run, [CallUsage(models=[], llm_spans=2, cost_usd=0.01)]
        )
        with patch(TRACED, _usage(usage)):
            defaults = launch_options(source_run).defaults

        assert (
            defaults.allowed_models,
            defaults.agent_cost_metered,
            defaults.agent_calls_unmeasured,
        ) == ([], True, False)

    def test_a_form_whose_every_call_went_unmeasured_says_their_cost_is_unknown(
        self, source_run
    ):
        # Every model call went through something the sandbox can't read: spans say
        # so, and none carries a cost.
        partial = CallUsage(models=[], llm_spans=0, cost_usd=None, partial=True)
        every = self._source_usage(source_run, [partial, partial])
        some = self._source_usage(
            source_run, [partial, CallUsage(models=[], llm_spans=1, cost_usd=0.01)]
        )

        def unmeasured(usage):
            with patch(TRACED, _usage(usage)):
                defaults = launch_options(source_run).defaults
            return defaults.agent_cost_metered, defaults.agent_calls_unmeasured

        # One measured call still measures the agent's cost.
        assert (unmeasured(every), unmeasured(some), unmeasured(None)) == (
            (True, True),
            (True, False),
            (False, False),
        )

    def test_a_form_whose_run_s_traces_cannot_be_read_says_so_instead_of_untraced(
        self, source_run
    ):
        with patch(TRACED, side_effect=TrajectDbError("down")):
            options = launch_options(source_run)

        assert (options.blocked.code, options.blocked.message) == (
            "fix_traces_unreadable",
            "could not read this run's traces; try again",
        )
        assert options.defaults.allowed_models == []

    def test_a_launch_whose_traces_cannot_be_read_is_refused_to_be_tried_again(
        self, source_run, user
    ):
        with patch(TRACED, side_effect=TrajectDbError("down")):
            with pytest.raises(HostedHarnessError) as refused:
                _launch(source_run, user)

        assert (
            refused.value.code,
            refused.value.status_code,
            refused.value.retryable,
        ) == ("fix_traces_unreadable", 503, True)
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_a_traced_agent_s_fix_is_locked_to_its_models_and_measures_its_calls(
        self, source_run, user
    ):
        usage = self._source_usage(
            source_run, [CallUsage(models=["m1"], llm_spans=2, cost_usd=0.01)]
        )
        with patch(TRACED, _usage(usage)):
            fix_run = _launch(source_run, user)

        request = engine_brief(fix_run).request
        assert (
            request.allowed_models,
            request.observes_models,
            request.meters_agent_cost,
            request.reply_latency_margin_pct,
            request.cost_margin_pct,
            request.cost_limit_usd,
        ) == (["m1"], True, True, 25, 25, None)

    @pytest.mark.parametrize(
        ("instrumentation", "spans", "measured"),
        [("none", True, True), ("none", False, False), ("traceai", True, False)],
    )
    def test_a_fix_from_a_run_the_sandbox_measured_says_so(
        self, source_run, user, instrumentation, spans, measured
    ):
        # An agent that names no tracing was seen only by the sandbox's own measuring, so
        # the fix page and the pull request say so, once that measuring exported spans.
        # A self-traced agent's never do.
        _measured_by_the_sandbox(source_run, instrumentation)
        usage = self._source_usage(
            source_run,
            [CallUsage(models=["gpt-5"], llm_spans=1, cost_usd=0.01)] if spans else [],
        )
        with patch(TRACED, _usage(usage)):
            fix_run = _launch(source_run, user)

        assert fix_run.request.get("measured_automatically") is measured

    def test_an_untraced_agent_s_fix_measures_nothing_it_cannot_see(
        self, source_run, user
    ):
        with patch(TRACED, _usage(None)):
            fix_run = _launch(source_run, user)

        request = FixRequest.model_validate(fix_run.request)
        assert (
            request.allowed_models,
            request.observes_models,
            request.meters_agent_cost,
        ) == ([], False, False)

    def test_spans_that_name_no_model_meter_cost_but_lock_nothing(
        self, source_run, user
    ):
        usage = self._source_usage(
            source_run, [CallUsage(models=[], llm_spans=2, cost_usd=0.01)]
        )
        with patch(TRACED, _usage(usage)):
            fix_run = _launch(source_run, user)

        request = FixRequest.model_validate(fix_run.request)
        assert (request.observes_models, request.meters_agent_cost) == (False, True)

    def test_the_user_s_models_and_limits_are_kept(self, source_run, user):
        # Allow switching to m2 under the agent's Constraints so the launch narrows it.
        agent = source_run.environment.agent_version.agent_definition
        set_epoch_constraints(
            agent, {"model": {"mode": "approved", "approved": ["m2"]}}
        )
        usage = self._source_usage(
            source_run, [CallUsage(models=["m1"], llm_spans=2, cost_usd=0.01)]
        )
        with patch(TRACED, _usage(usage)):
            fix_run = launch_fix_run(
                source_run,
                target_scenario_keys=[KEYS[0]],
                surfaces=[Surface.PROMPT],
                locked_paths=[],
                budget_usd=5.0,
                max_minutes=30,
                user=user,
                allowed_models=["m1", "m2", "m1"],
                reply_latency_margin_pct=10,
                cost_margin_pct=50,
                cost_limit_usd=0.02,
            )

        request = FixRequest.model_validate(fix_run.request)
        assert (
            request.allowed_models,
            request.reply_latency_margin_pct,
            request.cost_margin_pct,
            request.cost_limit_usd,
        ) == (["m1", "m2"], 10, 50, 0.02)

    def test_a_traced_agent_s_fix_that_leaves_out_a_model_its_run_called_is_refused(
        self, source_run, user
    ):
        usage = self._source_usage(
            source_run,
            [CallUsage(models=["m1", "vertex_ai/m2"], llm_spans=2, cost_usd=0.01)],
        )

        def launch(allowed):
            return launch_fix_run(
                source_run,
                target_scenario_keys=[KEYS[0]],
                surfaces=[Surface.PROMPT],
                locked_paths=[],
                budget_usd=5.0,
                max_minutes=30,
                user=user,
                allowed_models=allowed,
            )

        with patch(TRACED, _usage(usage)):
            with pytest.raises(HostedHarnessError) as refused:
                launch(["m1"])
            assert not AgentFixRun.no_workspace_objects.exists()
            # A provider prefix does not count, as in the engine's lock.
            fix_run = launch(["m1", "M2"])

        assert (refused.value.code, refused.value.status_code) == (
            "fix_models_exclude_source",
            400,
        )
        assert refused.value.message.endswith(": vertex_ai/m2")
        assert FixRequest.model_validate(fix_run.request).allowed_models == ["m1", "M2"]

    def test_a_traced_agent_s_fix_with_no_model_allowed_is_refused(
        self, source_run, user
    ):
        usage = self._source_usage(
            source_run, [CallUsage(models=["m1"], llm_spans=2, cost_usd=0.01)]
        )
        with patch(TRACED, _usage(usage)):
            refused = _refusal(
                launch_fix_run,
                source_run,
                target_scenario_keys=[KEYS[0]],
                surfaces=[Surface.PROMPT],
                locked_paths=[],
                budget_usd=5.0,
                max_minutes=30,
                user=user,
                allowed_models=[],
            )

        assert refused == ("fix_models_empty", 400)
        assert not AgentFixRun.no_workspace_objects.exists()


def _finished_and_sealed(run):
    """A check run whose calls finished with their own evals done, sealed and settled."""
    for execution in _executions(run):
        call = execution.call_execution
        call.status = CallExecution.CallStatus.COMPLETED
        metadata = {
            **(call.call_metadata or {}),
            "eval_started": True,
            "eval_completed": True,
        }
        if "hosted_harness_receipt" not in metadata:
            metadata["hosted_harness_receipt"] = {
                "scenario_key": execution.source_scenario.scenario_key,
                "status": "passed",
                "sub_goals": [
                    {"name": "refunded", "held": True, "reason": "refunded?"}
                ],
            }
        call.call_metadata = metadata
        call.save(update_fields=["status", "call_metadata"])
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        fix_cost_usd=Decimal("0.01")
    )
    SimTestExecution.objects.filter(id=run.test_execution_id).update(
        status=SimTestExecution.ExecutionStatus.COMPLETED
    )


class TestWinnerGrading:
    """A fix's check runs are graded only once it has a winner, and then only the runs its
    warnings compare: the baseline and the winner's final check."""

    def _fix(self, source_run):
        fix_run = _fix_run(source_run)
        candidate = _candidate(fix_run)
        runs = {
            "base": _check(fix_run, label="baseline-r1"),
            "screen": _check(
                fix_run, label="c1-target-r1", version_id=candidate.agent_version_id
            ),
            "final": _check(
                fix_run, label="c1-finalist-r1", version_id=candidate.agent_version_id
            ),
        }
        for run in runs.values():
            _finished_and_sealed(run)
        return fix_run, candidate, runs, _mapped_eval(source_run)

    def _won(self, fix_run, candidate):
        with (
            patch("simulate.services.harness_run_evals._dispatch_one") as dispatched,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            engine.apply_report(
                fix_run,
                EngineReport(stage="Select", winner_candidate_id=str(candidate.id)),
            )
        return dispatched

    def test_a_repeat_asked_for_again_is_graded_in_place_of_the_one_that_failed(
        self, source_run, settings
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.25"
        fix_run, candidate, runs, _config = self._fix(source_run)
        lost = _check(fix_run, label="baseline-r2")
        HostedHarnessJob.no_workspace_objects.filter(id=lost.id).update(state="failed")
        before = committed_usd(fix_run)
        again = _check(fix_run, label="baseline-r2-again")

        # Before a winner, the replacement holds simulation cost only ($0.50).
        assert committed_usd(fix_run) - before == Decimal("0.50")
        _finished_and_sealed(again)
        winner = AgentFixCandidate.no_workspace_objects.get(id=candidate.id)
        base, final = graded_check_runs(
            AgentFixRun.no_workspace_objects.get(id=fix_run.id), winner
        )
        assert [run.id for run in base] == [runs["base"].id, again.id]
        assert [run.id for run in final] == [runs["final"].id]

    def test_grading_whose_final_check_has_no_graded_call_is_not_done(self, source_run):
        fix_run, candidate, runs, config = self._fix(source_run)
        self._won(fix_run, candidate)
        # Every baseline verdict landed; no call of the final check finished to be graded.
        CallExecution.objects.filter(
            id__in=[one.call_execution_id for one in _executions(runs["base"])]
        ).update(eval_outputs={str(config.id): {"status": "completed", "output": True}})
        CallExecution.objects.filter(
            id__in=[one.call_execution_id for one in _executions(runs["final"])]
        ).update(status=CallExecution.CallStatus.FAILED)
        SimTestExecution.objects.filter(
            id__in=[runs["base"].test_execution_id, runs["final"].test_execution_id]
        ).update(status=SimTestExecution.ExecutionStatus.COMPLETED)

        assert eval_review(fix_run).grading == EvalGrading.INCOMPLETE

    def test_a_winner_grades_the_baseline_and_its_final_check_and_holds_them(
        self, source_run, settings
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.25"
        fix_run, candidate, runs, config = self._fix(source_run)
        # Before a winner, the settled baseline and final check hold only their sealed
        # simulation cost — no pending eval reserve.
        assert committed_usd(fix_run) == Decimal("0.03")

        dispatched = self._won(fix_run, candidate)

        graded = {
            str(execution.call_execution_id)
            for key in ("base", "final")
            for execution in _executions(runs[key])
        }
        assert {call.args[0] for call in dispatched.call_args_list} == graded
        assert {tuple(call.args[1]) for call in dispatched.call_args_list} == {
            (str(config.id),)
        }
        # Once grading starts (EVALUATING), each graded run holds its sealed simulation
        # cost plus its eval reserve until grading finishes; the screen stays at billed.
        assert committed_usd(fix_run) == Decimal("0.03") + 2 * Decimal("0.25")
        assert eval_review(fix_run).grading == EvalGrading.PENDING

    def test_a_winner_is_graded_on_every_billed_eval_not_only_the_first(
        self, source_run
    ):
        # Queueing one config reopens a call's eval side, so grading config by config
        # left every config but the first skipped as "pending" (proof 3, 12 Nov).
        fix_run, candidate, runs, first = self._fix(source_run)
        second = _mapped_eval(
            source_run, name="Accuracy", template_name="accuracy_regrade"
        )

        dispatched = self._won(fix_run, candidate)

        graded = {
            str(execution.call_execution_id)
            for key in ("base", "final")
            for execution in _executions(runs[key])
        }
        # One job per call carrying both configs: two jobs for one call each save
        # the call's whole eval_outputs and drop the other's verdict (slot 6, 12 Nov:
        # 177 of 576 verdicts lost when each config was its own job).
        assert len(dispatched.call_args_list) == len(graded)
        assert {
            call.args[0]: sorted(call.args[1]) for call in dispatched.call_args_list
        } == {call_id: sorted([str(first.id), str(second.id)]) for call_id in graded}

    def _limited(self, source_run, settings, budget_usd):
        """A fix with a winner to grade whose limit is ``budget_usd``, and a second eval
        added to the environment after its last check run was admitted."""
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.25"
        fix_run, candidate, runs, first = self._fix(source_run)
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            request={**fix_run.request, "budget_usd": budget_usd}
        )
        fix_run.refresh_from_db()
        # Before a winner, settled checks hold only their sealed $0.03 simulation cost.
        assert committed_usd(fix_run) == Decimal("0.03")
        added = _mapped_eval(
            source_run, name="Accuracy", template_name="accuracy_regrade"
        )
        graded = {
            str(execution.call_execution_id)
            for key in ("base", "final")
            for execution in _executions(runs[key])
        }
        return fix_run, candidate, graded, first, added

    def test_an_eval_added_mid_fix_is_not_graded_past_the_limit(
        self, source_run, settings
    ):
        fix_run, candidate, graded, first, _added = self._limited(
            source_run, settings, 0.6
        )

        dispatched = self._won(fix_run, candidate)

        # Both evals on both runs would bring the fix to $1.03 of its $0.60: the eval the
        # checks were held for is graded, the one added after them is not.
        queued = {
            call.args[0]: sorted(call.args[1]) for call in dispatched.call_args_list
        }
        assert queued == {call_id: [str(first.id)] for call_id in graded}
        evals = {config for configs in queued.values() for config in configs}
        priced = Decimal("0.03") + len(graded) * len(evals) * Decimal("0.25")
        assert priced <= Decimal("0.6")
        # While grading runs, committed_usd holds only the 1 queued eval ($0.53 <= $0.60),
        # not all 2 live environment evals ($1.03).
        assert committed_usd(fix_run) == priced <= Decimal("0.6")

    def test_an_eval_added_mid_fix_is_graded_when_the_limit_covers_it(
        self, source_run, settings
    ):
        fix_run, candidate, graded, first, added = self._limited(
            source_run, settings, 1.03
        )

        dispatched = self._won(fix_run, candidate)

        assert {
            call.args[0]: sorted(call.args[1]) for call in dispatched.call_args_list
        } == {call_id: sorted([str(first.id), str(added.id)]) for call_id in graded}

    def test_grading_no_eval_fits_queues_nothing(self, source_run, settings):
        fix_run, candidate, _graded, _first, _added = self._limited(
            source_run, settings, 0.5
        )

        dispatched = self._won(fix_run, candidate)

        dispatched.assert_not_called()
        winner = AgentFixCandidate.no_workspace_objects.get(id=candidate.id)
        assert winner.outcome == Outcome.WINNER
        assert eval_review(fix_run).grading == EvalGrading.INCOMPLETE
        fix_run.refresh_from_db()
        assert fix_run.engine_notes["grading_eval_count"] == 0
        # Even if a baseline is still in CSAT EVALUATING, 0 queued evals hold $0 eval reserve.
        base = HostedHarnessJob.no_workspace_objects.get(
            fix_run=fix_run, fix_label="baseline-r1"
        )
        SimTestExecution.objects.filter(id=base.test_execution_id).update(
            status=SimTestExecution.ExecutionStatus.EVALUATING
        )
        assert committed_usd(fix_run) == Decimal("0.03")

    def test_what_a_fix_holds_without_its_evals_reserves(self, source_run, settings):
        fix_run, candidate, _graded, _first, _added = self._limited(
            source_run, settings, 1.03
        )
        # Before a winner, no evals are held yet.
        assert committed_usd(fix_run) == Decimal("0.03")

        self._won(fix_run, candidate)

        # While grading runs, both evals are held on baseline and final; eval_count=0
        # reads only sealed simulation spend.
        assert committed_usd(fix_run) == Decimal("1.03")
        assert committed_usd(fix_run, eval_count=0) == Decimal("0.03")
        assert committed_usd(fix_run, eval_count=1) == Decimal("0.53")

    def test_a_failed_hand_off_unstamps_every_config_of_the_calls_it_did_not_reach(
        self, source_run
    ):
        fix_run, _, _, first = self._fix(source_run)
        second = _mapped_eval(
            source_run, name="Accuracy", template_name="accuracy_regrade"
        )
        run = _check(fix_run, label="baseline-r2", keys=KEYS)
        _finished_and_sealed(run)
        calls = sorted(str(e.call_execution_id) for e in _executions(run))
        assert len(calls) == 2

        def _hand_off(*args, **kwargs):
            if kwargs["args"] == (calls[1],):
                raise RuntimeError("broker unreachable")

        with (
            patch(
                "simulate.services.test_executor._run_simulate_evaluations_task.apply_async",
                side_effect=_hand_off,
            ) as hand_off,
            TestCase.captureOnCommitCallbacks(execute=True),
            transaction.atomic(),
        ):
            queue_evals_for_finished_calls(
                run.test_execution, [first, second], keep_replaced=False
            )

        assert [call.kwargs["args"][0] for call in hand_off.call_args_list] == calls[:2]
        assert sorted(
            hand_off.call_args_list[0].kwargs["kwargs"]["eval_config_ids"]
        ) == sorted([str(first.id), str(second.id)])
        reached = CallExecution.objects.get(id=calls[0])
        assert set(reached.call_metadata["eval_queued"]) == {
            str(first.id),
            str(second.id),
        }
        for call_id in calls[1:]:
            call = CallExecution.objects.get(id=call_id)
            assert not set(call.call_metadata.get("eval_queued") or {}) & {
                str(first.id),
                str(second.id),
            }
            assert str(first.id) not in (call.eval_outputs or {})
            assert str(second.id) not in (call.eval_outputs or {})
            assert call.call_metadata["eval_completed"] is True

    def test_a_fix_with_no_winner_pays_for_no_evals(self, source_run):
        fix_run, candidate, _, _ = self._fix(source_run)

        with patch(
            "simulate.services.agent_fix_engine.queue_evals_for_finished_calls"
        ) as queue:
            engine.apply_report(
                fix_run,
                EngineReport(
                    stage="Select",
                    candidates=[
                        CandidateUpdate(
                            candidate_id=str(candidate.id), outcome="rejected"
                        )
                    ],
                ),
            )

        queue.assert_not_called()
        assert eval_review(fix_run).grading == EvalGrading.NONE

    def test_the_winner_ships_only_once_grading_is_no_longer_pending(self, source_run):
        fix_run, candidate, runs, config = self._fix(source_run)
        self._won(fix_run, candidate)
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(state=State.READY)
        winner = AgentFixCandidate.no_workspace_objects.get(id=candidate.id)

        assert _refusal(require_shippable, winner, override_reason="") == (
            "fix_grading_pending",
            409,
        )

        # One job was lost: the evals did not check all of it, and it ships anyway.
        for key in ("base", "final"):
            CallExecution.objects.filter(
                id__in=[one.call_execution_id for one in _executions(runs[key])]
            ).update(eval_outputs={str(config.id): {"status": "timed_out"}})
            SimTestExecution.objects.filter(id=runs[key].test_execution_id).update(
                status=SimTestExecution.ExecutionStatus.COMPLETED
            )
        assert eval_review(fix_run).grading == EvalGrading.INCOMPLETE
        require_shippable(
            AgentFixCandidate.no_workspace_objects.get(id=candidate.id),
            override_reason="",
        )


class TestRetryGrading:
    """A retry reads again the baselines the failed fix finished, and its winner grades
    them: their evals are the retry's to hold and pay, never the failed fix's."""

    def _retry(self, source_run, user, *, labels=("baseline-r1",)):
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        finished = {label: _check(failed, label=label) for label in labels}
        for run in finished.values():
            _finished_and_sealed(run)
            HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
                state="completed"
            )
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with TestCase.captureOnCommitCallbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING
        )
        retried.refresh_from_db()
        return failed, retried, finished

    def _limit(self, fix_run, budget_usd):
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            request={**fix_run.request, "budget_usd": budget_usd}
        )
        fix_run.refresh_from_db()

    def test_a_baseline_read_again_holds_no_evals_until_grading_starts(
        self, source_run, user, settings, temporal
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.25"
        _mapped_eval(source_run)
        _failed, retried, finished = self._retry(source_run, user)
        self._limit(retried, 0.7)
        candidate = _candidate(retried)

        assert _check(retried, label="baseline-r1").id == finished["baseline-r1"].id
        # Its simulation was the failed fix's, and no eval is held while there is no winner.
        assert committed_usd(retried) == Decimal("0")
        # So a screen whose simulation fits ($0.50 <= $0.70) is admitted.
        screen = _check(
            retried, label="c1-target-r1", version_id=candidate.agent_version_id
        )
        assert screen.fix_run_id == retried.id

    def test_a_baseline_is_read_again_even_when_speculative_evals_exceed_the_limit(
        self, source_run, user, settings, temporal
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.25"
        _mapped_eval(source_run)
        _failed, retried, finished = self._retry(source_run, user)
        self._limit(retried, 0.2)

        assert _check(retried, label="baseline-r1").id == finished["baseline-r1"].id
        finished["baseline-r1"].refresh_from_db()
        assert finished["baseline-r1"].graded_for_id == retried.id
        assert committed_usd(retried) == Decimal("0")

    def test_what_the_evals_of_a_baseline_read_again_bill_is_the_retry_s_spend(
        self, source_run, user, temporal
    ):
        _mapped_eval(source_run)
        failed, retried, finished = self._retry(source_run, user)
        _check(retried, label="baseline-r1")
        spent = dict(
            with_spend(
                AgentFixRun.no_workspace_objects.filter(id__in=[failed.id, retried.id])
            ).values_list("id", "fix_spent_usd")
        )

        accrue_run_eval_cost(finished["baseline-r1"].test_execution_id, 25)

        now = dict(
            with_spend(
                AgentFixRun.no_workspace_objects.filter(id__in=[failed.id, retried.id])
            ).values_list("id", "fix_spent_usd")
        )
        assert now[retried.id] - spent[retried.id] == Decimal("0.25")
        assert now[failed.id] == spent[failed.id]

    def test_a_top_up_of_a_run_a_retry_adopted_is_its_payer_s_spend_alone(
        self, source_run, user, temporal
    ):
        """A later winner's top-up of a baseline a retry adopted bills that winner only:
        the adopter keeps what its own grading billed, and the failed fix nothing."""
        _mapped_eval(source_run)
        failed, retried, finished = self._retry(source_run, user)
        _check(retried, label="baseline-r1")
        run = finished["baseline-r1"]
        run.refresh_from_db()
        assert run.graded_for_id == retried.id
        later = _fix_run(source_run, state=State.READY)
        AgentFixEvalTopUp.no_workspace_objects.create(fix_run=later, run=run)
        ids = [failed.id, retried.id, later.id]

        def spent():
            return dict(
                with_spend(
                    AgentFixRun.no_workspace_objects.filter(id__in=ids)
                ).values_list("id", "fix_spent_usd")
            )

        before = spent()
        accrue_run_eval_cost(run.test_execution_id, 25)
        accrue_run_eval_cost(run.test_execution_id, 100, top_up_for=str(later.id))
        now = spent()

        assert {one: now[one] - before[one] for one in ids} == {
            failed.id: 0,
            retried.id: Decimal("0.25"),
            later.id: Decimal("1.00"),
        }

    def test_the_same_baseline_asked_for_twice_at_once_is_adopted_once(
        self, source_run, user, settings, temporal
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.25"
        _mapped_eval(source_run)
        _failed, retried, finished = self._retry(source_run, user)
        self._limit(retried, 0.3)
        # The second request read the run before the first adopted it.
        stale = HostedHarnessJob.no_workspace_objects.get(id=finished["baseline-r1"].id)
        _check(retried, label="baseline-r1")

        with patch.object(engine, "_finished_earlier", return_value=stale):
            again = _check(retried, label="baseline-r1")

        assert again.id == finished["baseline-r1"].id
        assert committed_usd(retried) == Decimal("0")
        # Pre-winner CSAT EVALUATING on the adopted baseline holds no eval reserve.
        SimTestExecution.objects.filter(
            id=finished["baseline-r1"].test_execution_id
        ).update(status=SimTestExecution.ExecutionStatus.EVALUATING)
        assert committed_usd(retried) == Decimal("0")
        # Once the retry has a winner grading the adopted baseline, its eval is held once.
        AgentFixCandidate.no_workspace_objects.filter(id=_candidate(retried).id).update(
            outcome=Outcome.WINNER
        )
        assert committed_usd(retried) == Decimal("0.25")

    def test_a_retry_s_winner_holds_the_evals_it_grades_until_they_finish(
        self, source_run, user, settings, temporal
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.25"
        _mapped_eval(source_run)
        failed, retried, finished = self._retry(source_run, user)
        baseline = finished["baseline-r1"]
        _check(retried, label="baseline-r1")
        # The retry won and closed; its winner's grading runs the baseline's evals.
        AgentFixCandidate.no_workspace_objects.filter(id=_candidate(retried).id).update(
            outcome=Outcome.WINNER
        )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(state=State.READY)
        SimTestExecution.objects.filter(id=baseline.test_execution_id).update(
            status=SimTestExecution.ExecutionStatus.EVALUATING
        )

        # The retry holds them; the failed fix holds only the simulation it paid for.
        assert committed_usd(retried) == Decimal("0.25")
        assert committed_usd(failed) == Decimal("0.01")

        SimTestExecution.objects.filter(id=baseline.test_execution_id).update(
            status=SimTestExecution.ExecutionStatus.COMPLETED
        )
        assert committed_usd(retried) == Decimal("0")

    def test_a_retry_grades_only_the_baselines_it_read_again(
        self, source_run, user, temporal
    ):
        _mapped_eval(source_run)
        _failed, retried, finished = self._retry(
            source_run, user, labels=("baseline-r1", "baseline-r2")
        )
        _check(retried, label="baseline-r1")
        candidate = _candidate(retried)
        _finished_and_sealed(
            _check(
                retried, label="c1-finalist-r1", version_id=candidate.agent_version_id
            )
        )

        base, _final = graded_check_runs(
            AgentFixRun.no_workspace_objects.get(id=retried.id), candidate
        )
        # The second repeat was never asked for again: its evals were never held.
        assert [run.id for run in base] == [finished["baseline-r1"].id]


class TestCheckRunEvalCost:
    def test_a_job_written_without_the_eval_cost_column_starts_at_zero(self):
        # A build from before the column inserts jobs without it, during a rollout.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT column_default FROM information_schema.columns"
                " WHERE table_name = %s AND column_name = %s",
                ["simulate_hosted_harness_job", "fix_eval_cost_usd"],
            )
            (default,) = cursor.fetchone()

        assert default is not None
        assert Decimal(default.split("::")[0].strip("'()")) == 0

    def test_an_eval_s_bill_is_counted_on_check_and_ordinary_runs(self, source_run):
        fix_run = _fix_run(source_run)
        run = _check(fix_run)

        accrue_run_eval_cost(run.test_execution_id, 250)
        accrue_run_eval_cost(run.test_execution_id, Decimal("12.5"))
        accrue_run_eval_cost(source_run.test_execution_id, 999)

        run.refresh_from_db()
        source_run.refresh_from_db()
        assert run.fix_eval_cost_usd == Decimal("2.6250")
        assert source_run.fix_eval_cost_usd == Decimal("9.9900")
        # Epoch spend still sums only its own check runs, not the source run.
        row = with_spend(AgentFixRun.no_workspace_objects.filter(id=fix_run.id)).get()
        assert row.fix_spent_usd == Decimal("2.6250")

    def test_a_deleted_check_run_stays_its_fix_s_and_its_eval_bill_is_counted(
        self, source_run
    ):
        fix_run = _fix_run(source_run)
        run = _check(fix_run)
        HostedHarnessJob.all_objects.filter(id=run.id).update(
            deleted=True, deleted_at=timezone.now()
        )

        assert is_fix_check_run(run.test_execution_id)
        assert eval_source(run.test_execution_id) == FIX_CHECK_RUN_EVAL_SOURCE
        accrue_run_eval_cost(run.test_execution_id, 40)
        assert HostedHarnessJob.all_objects.get(id=run.id).fix_eval_cost_usd == Decimal(
            "0.4000"
        )

    def test_a_baseline_reserves_simulation_only_even_with_billed_evals(
        self, source_run, settings, temporal
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "1"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.25"
        fix_run = _fix_run(source_run, budget_usd=1.5, spent_usd=Decimal("0.5"))
        _mapped_eval(source_run)

        # $0.50 spent and $1.00 simulation for the baseline fit inside $1.50; evals wait
        # for a winner.
        run = _check(fix_run, label="baseline-r1")
        assert run.fix_run_id == fix_run.id
        brief = engine_brief(fix_run)
        assert (
            brief.worst_case_usd_per_execution,
            brief.worst_case_usd_per_graded_execution,
        ) == (1.0, 1.0)
        # A second baseline repeat would bring committed to $2.50 > $1.50 and is refused.
        assert _refusal(_check, fix_run, label="baseline-r2") == (
            "fix_budget_exhausted",
            402,
        )

    def test_a_settled_graded_run_holds_evals_only_while_evaluating(
        self, source_run, settings
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.25"
        fix_run = _fix_run(source_run)
        _mapped_eval(source_run)
        run = _check(fix_run, label="baseline-r1")
        # The baseline ends and its usage seals: no winner yet, so no eval is held.
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            fix_cost_usd=Decimal("0.1")
        )
        SimTestExecution.objects.filter(id=run.test_execution_id).update(
            status=SimTestExecution.ExecutionStatus.COMPLETED
        )

        assert committed_usd(fix_run) == Decimal("0.1")

        # Pre-winner EVALUATING (post-call CSAT) holds simulation worst case only, no evals.
        SimTestExecution.objects.filter(id=run.test_execution_id).update(
            status=SimTestExecution.ExecutionStatus.EVALUATING
        )
        assert committed_usd(fix_run) == Decimal("0.5")

        # When a winner's grading runs, the run holds its sealed cost plus its eval.
        AgentFixCandidate.no_workspace_objects.filter(id=_candidate(fix_run).id).update(
            outcome=Outcome.WINNER
        )
        assert committed_usd(fix_run) == Decimal("0.35")

        # Once grading finishes, the hold drops back to actual spend.
        SimTestExecution.objects.filter(id=run.test_execution_id).update(
            status=SimTestExecution.ExecutionStatus.COMPLETED
        )
        assert committed_usd(fix_run) == Decimal("0.1")

    def test_in_flight_check_runs_hold_simulation_only_before_grading(
        self, source_run, settings
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.25"
        fix_run = _fix_run(source_run)
        candidate = _candidate(fix_run)
        _mapped_eval(source_run)

        _check(fix_run, label="c1-target-r1", version_id=candidate.agent_version_id)
        assert committed_usd(fix_run) == Decimal("0.5")
        _check(fix_run, label="variations")
        assert committed_usd(fix_run) == Decimal("1.0")
        _check(fix_run, label="baseline-r1")
        _check(fix_run, label="c1-finalist-r1", version_id=candidate.agent_version_id)
        assert committed_usd(fix_run) == Decimal("2.0")

    def test_a_small_limit_takes_check_runs_whose_simulation_fits(
        self, source_run, settings, temporal
    ):
        """A tight budget admits baseline and screen runs based on simulation cost only."""
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.25"
        fix_run = _fix_run(source_run, budget_usd=0.6)
        candidate = _candidate(fix_run)
        _mapped_eval(source_run)

        baseline = _check(fix_run, label="baseline-r1")
        assert baseline.fix_run_id == fix_run.id
        # A second in-flight run pushes simulation holds to $1.00 > $0.60 and is refused.
        assert _refusal(
            _check, fix_run, label="c1-target-r1", version_id=candidate.agent_version_id
        ) == ("fix_budget_exhausted", 402)


class TestPendingEvalHold:
    """Ungraded check runs hold simulation cost only; eval budget is enforced and held
    once a winner actually triggers grading."""

    def test_thirty_case_suite_with_four_evals_fits_base_and_verify_in_default_budget(
        self, environment, user, settings
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.05"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.02"
        names = [f"Case {idx}" for idx in range(30)]
        keys = [_key(name) for name in names]
        record_authoring(
            environment, _authoring(names=names), origin="manual", user=user
        )
        environment.refresh_from_db()
        _proved_on(environment, environment.environment_version)
        source = _run(environment, keys=keys)
        configs = [
            _mapped_eval(source, name=f"Eval {idx}", template_name=f"eval_{idx}_hold")
            for idx in range(4)
        ]
        fix_run = _fix_run(source, budget_usd=15.0)
        candidate = _candidate(fix_run)

        brief = engine_brief(fix_run)
        assert (
            brief.worst_case_usd_per_execution,
            brief.worst_case_usd_per_graded_execution,
        ) == (0.05, 0.05)

        base_runs = [
            _check(fix_run, label=f"baseline-r{rep}", keys=keys, repeat=rep)
            for rep in (1, 2, 3)
        ]
        # 90 in-flight base executions hold simulation worst case ($4.50), not evals ($11.70).
        assert committed_usd(fix_run) == Decimal("4.50")

        # Post-call CSAT scoring puts completed runs into EVALUATING before any winner exists:
        # still simulation worst case ($4.50), never the $7.20 phantom eval reserve.
        SimTestExecution.objects.filter(
            id__in=[run.test_execution_id for run in base_runs]
        ).update(status=SimTestExecution.ExecutionStatus.EVALUATING)
        assert committed_usd(fix_run) == Decimal("4.50")

        for run in base_runs:
            _finished_and_sealed(run)
            HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
                fix_cost_usd=Decimal("1.47")
            )
        # Sealed base runs hold only their actual cost ($4.41), no pending evals ($7.20).
        assert committed_usd(fix_run) == Decimal("4.41")

        screen = _check(
            fix_run,
            label="c1-target-r1",
            version_id=candidate.agent_version_id,
            keys=keys,
        )
        _finished_and_sealed(screen)
        HostedHarnessJob.no_workspace_objects.filter(id=screen.id).update(
            fix_cost_usd=Decimal("1.50")
        )
        assert committed_usd(fix_run) == Decimal("5.91")

        final_runs = [
            _check(
                fix_run,
                label=f"c1-finalist-r{rep}",
                version_id=candidate.agent_version_id,
                keys=keys,
                repeat=rep,
            )
            for rep in (1, 2, 3)
        ]
        assert committed_usd(fix_run) == Decimal("10.41")

        for run in final_runs:
            _finished_and_sealed(run)
            HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
                fix_cost_usd=Decimal("1.47")
            )
        assert committed_usd(fix_run) == Decimal("10.32")

        with (
            patch("simulate.services.harness_run_evals._dispatch_one") as dispatched,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            engine.apply_report(
                fix_run,
                EngineReport(stage="Select", winner_candidate_id=str(candidate.id)),
            )

        # $4.68 left of $15.00; 180 graded executions * $0.02 = $3.60 per eval -> 1 config fits.
        queued_configs = {tuple(call.args[1]) for call in dispatched.call_args_list}
        assert queued_configs == {(str(configs[0].id),)}
        assert len(dispatched.call_args_list) == 180
        # While grading runs, committed holds exact queued evals ($10.32 + $3.60 = $13.92 <= $15),
        # not all 4 live evals ($24.72), and stays stable if another eval is added mid-grading.
        assert committed_usd(fix_run, eval_count=0) == Decimal("10.32")
        assert committed_usd(fix_run) == Decimal("13.92") <= Decimal("15.00")
        _mapped_eval(source, name="Eval 4", template_name="eval_4_mid_grading")
        assert committed_usd(fix_run) == Decimal("13.92")

        accrue_run_eval_cost(base_runs[0].test_execution_id, 180)
        SimTestExecution.objects.filter(
            id__in=[run.test_execution_id for run in (*base_runs, *final_runs)]
        ).update(status=SimTestExecution.ExecutionStatus.COMPLETED)
        row = with_spend(AgentFixRun.no_workspace_objects.filter(id=fix_run.id)).get()
        assert row.fix_spent_usd == Decimal("12.12")
        assert row.committed_usd == Decimal("12.12")

    def test_evaluating_run_whose_simulation_exceeded_worst_case_still_holds_its_evals(
        self, source_run, settings
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.25"
        fix_run = _fix_run(source_run)
        _mapped_eval(source_run)
        run = _check(fix_run, label="baseline-r1")
        _finished_and_sealed(run)
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            fix_cost_usd=Decimal("1.00")
        )
        assert committed_usd(fix_run) == Decimal("1.00")

        # Pre-winner CSAT EVALUATING holds only the sealed simulation cost ($1.00), no evals.
        SimTestExecution.objects.filter(id=run.test_execution_id).update(
            status=SimTestExecution.ExecutionStatus.EVALUATING
        )
        assert committed_usd(fix_run) == Decimal("1.00")

        # Once a winner exists, the eval reserve ($0.25) sits on top of sealed simulation ($1.00).
        AgentFixCandidate.no_workspace_objects.filter(id=_candidate(fix_run).id).update(
            outcome=Outcome.WINNER
        )
        assert committed_usd(fix_run) == Decimal("1.25")
        assert committed_usd(fix_run, eval_count=0) == Decimal("1.00")

        # Actual billed evals exceeding the reserve take over immediately.
        accrue_run_eval_cost(run.test_execution_id, 40)
        assert committed_usd(fix_run) == Decimal("1.40")

        SimTestExecution.objects.filter(id=run.test_execution_id).update(
            status=SimTestExecution.ExecutionStatus.COMPLETED
        )
        assert committed_usd(fix_run) == Decimal("1.40")

    def test_rejected_finalist_holds_no_pending_evals_and_allows_second_finalist(
        self, source_run, settings
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.25"
        fix_run = _fix_run(source_run, budget_usd=0.65)
        first = _candidate(fix_run, attempt=1)
        second = _candidate(fix_run, attempt=2)
        _mapped_eval(source_run, name="Eval 1", template_name="eval_rej_1")
        _mapped_eval(source_run, name="Eval 2", template_name="eval_rej_2")

        base = _check(fix_run, label="baseline-r1")
        _finished_and_sealed(base)
        HostedHarnessJob.no_workspace_objects.filter(id=base.id).update(
            fix_cost_usd=Decimal("0.05")
        )
        final_1 = _check(
            fix_run, label="c1-finalist-r1", version_id=first.agent_version_id
        )
        _finished_and_sealed(final_1)
        HostedHarnessJob.no_workspace_objects.filter(id=final_1.id).update(
            fix_cost_usd=Decimal("0.05")
        )
        AgentFixCandidate.no_workspace_objects.filter(id=first.id).update(
            outcome=Outcome.REJECTED
        )
        assert committed_usd(fix_run) == Decimal("0.10")

        final_2 = _check(
            fix_run, label="c2-finalist-r1", version_id=second.agent_version_id
        )
        assert final_2.fix_run_id == fix_run.id
        assert committed_usd(fix_run) == Decimal("0.60")

    def test_pre_winner_csat_and_rejected_finalist_evaluating_hold_no_evals(
        self, source_run, settings
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "1.0"
        fix_run = _fix_run(source_run, budget_usd=10.0)
        rejected = _candidate(fix_run, attempt=1)
        winner = _candidate(fix_run, attempt=2)
        _mapped_eval(source_run, name="Eval 1", template_name="eval_csat_1")
        _mapped_eval(source_run, name="Eval 2", template_name="eval_csat_2")

        base = _check(fix_run, label="baseline-r1")
        _finished_and_sealed(base)
        HostedHarnessJob.no_workspace_objects.filter(id=base.id).update(
            fix_cost_usd=Decimal("0.10")
        )
        rejected_final = _check(
            fix_run, label="c1-finalist-r1", version_id=rejected.agent_version_id
        )
        _finished_and_sealed(rejected_final)
        HostedHarnessJob.no_workspace_objects.filter(id=rejected_final.id).update(
            fix_cost_usd=Decimal("0.10")
        )
        winner_final = _check(
            fix_run, label="c2-finalist-r1", version_id=winner.agent_version_id
        )
        _finished_and_sealed(winner_final)
        HostedHarnessJob.no_workspace_objects.filter(id=winner_final.id).update(
            fix_cost_usd=Decimal("0.10")
        )
        # Rejected finalist is still stuck in post-call CSAT EVALUATING when winner wins.
        SimTestExecution.objects.filter(id=rejected_final.test_execution_id).update(
            status=SimTestExecution.ExecutionStatus.EVALUATING
        )
        # No winner yet: rejected finalist holds simulation worst case ($0.50), zero evals.
        assert committed_usd(fix_run) == Decimal("0.70")

        AgentFixCandidate.no_workspace_objects.filter(id=rejected.id).update(
            outcome=Outcome.REJECTED
        )
        # Winner wins with room for 1 eval on base + winner_final ($2.00):
        # remaining budget = $10.00 - $0.70 = $9.30 -> both evals fit if budget is 10, so
        # cap budget to $3.00 ($2.30 left -> only 1 eval fits on the 2 graded runs).
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            request={**fix_run.request, "budget_usd": 3.0}
        )
        fix_run.refresh_from_db()
        with (
            patch("simulate.services.harness_run_evals._dispatch_one"),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            engine.apply_report(
                fix_run,
                EngineReport(stage="Select", winner_candidate_id=str(winner.id)),
            )

        # Rejected finalist in EVALUATING holds simulation worst case ($0.50), zero evals;
        # base ($0.10 + $1.00) + winner_final ($0.10 + $1.00) hold only the 1 queued eval.
        assert committed_usd(fix_run) == Decimal("2.70") <= Decimal("3.00")

        # When zero evals fit within budget (grading_eval_count == 0), a baseline still in
        # CSAT EVALUATING holds no live eval reserve either.
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            engine_notes={"grading_eval_count": 0}
        )
        assert committed_usd(fix_run) == Decimal("0.70")

    def test_retried_fix_adopts_finished_baseline_without_holding_speculative_evals(
        self, source_run, user, settings, temporal
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.25"
        _mapped_eval(source_run, name="Eval 1", template_name="eval_retry_1")
        _mapped_eval(source_run, name="Eval 2", template_name="eval_retry_2")
        failed = _fix_run(source_run, token_hash=hash_secret("t"))
        baseline = _check(failed, label="baseline-r1")
        _finished_and_sealed(baseline)
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            state="completed"
        )
        close_fix_run(failed.id, State.FAILED, failure={"code": "x", "message": "m"})
        with TestCase.captureOnCommitCallbacks(execute=True):
            retried = retry_fix_run(
                AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
            )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=State.RUNNING,
            request={**retried.request, "budget_usd": 0.60},
        )
        retried.refresh_from_db()
        candidate = _candidate(retried)

        reused = _check(retried, label="baseline-r1")
        assert reused.id == baseline.id
        baseline.refresh_from_db()
        assert baseline.graded_for_id == retried.id
        # Adopting an already-paid baseline holds $0 while searching, so the screen fits.
        assert committed_usd(retried) == Decimal("0")
        screen = _check(
            retried, label="c1-target-r1", version_id=candidate.agent_version_id
        )
        assert screen.fix_run_id == retried.id

        # Pre-winner CSAT EVALUATING on the adopted baseline still holds $0 evals.
        SimTestExecution.objects.filter(id=baseline.test_execution_id).update(
            status=SimTestExecution.ExecutionStatus.EVALUATING
        )
        assert committed_usd(retried) == Decimal("0.50")

        # Once the retry has a winner grading the adopted baseline, its evals are held.
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            outcome=Outcome.WINNER
        )
        assert committed_usd(retried) == Decimal("1.00")
        SimTestExecution.objects.filter(id=baseline.test_execution_id).update(
            status=SimTestExecution.ExecutionStatus.COMPLETED
        )
        assert committed_usd(retried) == Decimal("0.50")


class TestPullRequestEvals:
    def _body(self, source_run, review, outcome=Outcome.WINNER):
        from simulate.services import agent_fix_github

        fix_run = _fix_run(source_run)
        candidate = _candidate(fix_run)
        # A pull request comes from a finished fix.
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(state=State.READY)
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            outcome=outcome
        )
        candidate.refresh_from_db()
        with patch.object(agent_fix_github, "eval_review", return_value=review):
            return agent_fix_github._description(candidate, b"")[1]

    def test_the_body_names_each_eval_the_winner_does_worse_on(self, source_run):
        warning = EvalWarning(
            name="Politeness",
            pass_rate=0.25,
            base_pass_rate=1.0,
            trials=12,
            base_trials=12,
        )
        body = self._body(
            source_run,
            EvalReview(grading=EvalGrading.DONE, warnings=[warning], compared=1),
        )
        assert "**Platform evals this change does worse on.**" in body
        assert "They do not pick the winner" in body
        assert (
            "- Politeness: 25% passed (12 trials), 100% on the current version (12 trials)"
            in body
        )

    def test_the_body_says_when_no_eval_did_worse_or_grading_did_not_finish(
        self, source_run
    ):
        assert "Platform evals: none did worse than the current version." in self._body(
            source_run, EvalReview(grading=EvalGrading.DONE, compared=1)
        )
        assert (
            "- Platform evals did not finish on this candidate, so their results are"
            " missing. Review it closely."
            in self._body(
                source_run, EvalReview(grading=EvalGrading.INCOMPLETE, compared=1)
            )
        )

    def test_the_body_says_nothing_about_evals_none_ran_or_graded(self, source_run):
        for review, outcome in (
            (EvalReview(grading=EvalGrading.DONE, compared=0), Outcome.WINNER),
            (EvalReview(grading=EvalGrading.NONE), Outcome.FINALIST),
        ):
            assert "Platform evals" not in self._body(source_run, review, outcome)


def _diff(*files: tuple[str, int, int]) -> bytes:
    """A unified diff changing each (path, added, removed) file."""
    lines = []
    for path, added, removed in files:
        lines += [
            f"diff --git a/{path} b/{path}",
            f"--- a/{path}",
            f"+++ b/{path}",
            f"@@ -1,{removed} +1,{added} @@",
            # A removed line that itself starts with dashes is still a removed line.
            *(f"--- old line {n}" for n in range(removed)),
            *(f"+new line {n}" for n in range(added)),
        ]
    return ("\n".join(lines) + "\n").encode()


_TIERS = [
    {"name": "static", "status": "passed", "detail": "Lint and types pass."},
    {"name": "target", "status": "passed", "detail": "0/8 → 5/8 | 2 repeats"},
    {"name": "held-back", "status": "passed", "detail": "1/4 → 3/4"},
    {"name": "must-pass", "status": "passed", "detail": "All 6 held."},
    {"name": "repeats", "status": "passed", "detail": "3 of 3 repeats agree."},
    {"name": "ceilings", "status": "passed", "detail": "Within the limits."},
]
_CAUSES = [
    "The agent books the date the caller first said, not the one they corrected to.",
    "It never reads the booking back before it confirms.",
]
_PATCH = _diff(
    ("concierge/agents.py", 12, 3), ("prompts/booking.md", 4, 1), ("config.yaml", 1, 1)
)


class TestVerdictTiers:
    """An older engine's cost and latency check, for an agent whose cost is not metered,
    judged the reply time alone: it reads as that reply time and a cost unknown."""

    _LATENCY = {"name": "reply latency", "detail": ""}
    _COST = {"name": "agent cost", "status": "skipped", "detail": ""}

    @staticmethod
    def _candidate(tiers, **request_fields):
        request = FixRequest(
            target_scenario_keys=["k1"],
            failing_sub_goals=["g1"],
            surfaces=[Surface.PROMPT],
            budget_usd=1,
            max_minutes=10,
            **request_fields,
        )
        return SimpleNamespace(
            verdict=None if tiers is None else {"accepted": True, "tiers": tiers},
            fix_run=SimpleNamespace(request=request.model_dump(mode="json")),
        )

    @staticmethod
    def _read(candidate):
        return verdict_tiers(candidate)

    @staticmethod
    def _tiers(*tiers):
        return [VerdictTier.model_validate(tier) for tier in tiers]

    @pytest.mark.parametrize(
        ("status", "reads", "parts"),
        [
            ("passed", "skipped", [{**_LATENCY, "status": "passed"}, _COST]),
            ("failed", "failed", [{**_LATENCY, "status": "failed"}, _COST]),
            # A skipped one may not have measured the reply time either.
            ("skipped", "skipped", [_COST]),
        ],
    )
    def test_an_unmetered_agents_older_ceilings_read_as_reply_time_and_cost_unknown(
        self, status, reads, parts
    ):
        old = {"name": "ceilings", "status": status, "detail": "latency 3.2s"}
        static = {"name": "static", "status": "passed", "detail": "", "parts": []}

        tiers = self._read(self._candidate([static, old]))

        assert tiers == self._tiers(
            static,
            {
                "name": "ceilings",
                "status": reads,
                "detail": "latency 3.2s",
                "parts": parts,
            },
        )

    def test_a_metered_agents_check_and_a_newer_engines_parts_stay_as_sent(self):
        old = {
            "name": "ceilings",
            "status": "passed",
            "detail": "cost within",
            "parts": [],
        }
        newer = {
            **old,
            "status": "skipped",
            "parts": [
                {"name": "agent cost", "status": "skipped", "detail": "untraced"}
            ],
        }

        assert self._read(
            self._candidate([old], meters_agent_cost=True)
        ) == self._tiers(old)
        assert self._read(self._candidate([newer])) == self._tiers(newer)
        assert self._read(self._candidate(None)) == []

    def test_the_checks_read_as_typed_tiers_and_a_missing_field_reads_its_default(self):
        # A check stored before its detail and parts existed.
        tiers = verdict_tiers(self._candidate([{"name": "static", "status": "passed"}]))

        assert tiers == [VerdictTier(name="static", status="passed")]
        assert (tiers[0].detail, tiers[0].parts) == ("", [])


class TestPullRequestDescription:
    """The pull request's title says what the whole change does, and its body lays out
    the verdict, the files, why, what could still go wrong, and where it came from."""

    @pytest.fixture(autouse=True)
    def _frontend(self, settings):
        settings.FRONTEND_BASE_URL = "https://app.example"

    def _described(
        self,
        source_run,
        *,
        held_back=4,
        diagnosis=None,
        verdict=None,
        outcome=Outcome.WINNER,
        override_reason="",
        report=None,
        plan=None,
        evidence=None,
        patch_body=_PATCH,
        request_fields=None,
        summary="Changed only prompts (booking.md).",
    ):
        fix_run = _fix_run(source_run, diagnosis=diagnosis, report=report, plan=plan)
        request = {
            **fix_run.request,
            "held_back_scenario_keys": [f"held-{n}" for n in range(held_back)],
            **(request_fields or {}),
        }
        if evidence is not None:
            request["evidence"] = evidence
        candidate = _candidate(fix_run)
        # A pull request comes from a finished fix.
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            state=State.READY, request=request
        )
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            outcome=outcome,
            verdict=verdict
            or {
                "accepted": True,
                "reason": "passed every tier",
                "target_pass_rate": [0, 0.625],
                "held_back_pass_rate": [0.25, 0.75],
                "tiers": _TIERS,
            },
            override_reason=override_reason,
            summary=summary,
        )
        candidate = AgentFixCandidate.no_workspace_objects.select_related(
            "fix_run"
        ).get(id=candidate.id)
        none_graded = EvalReview(grading=EvalGrading.NONE)
        with patch.object(agent_fix_github, "eval_review", return_value=none_graded):
            return candidate, *agent_fix_github._description(candidate, patch_body)

    # Text the engine, a check or the agent's repository wrote, made to read as the page's
    # own markup: it closes the folded section, adds a heading, an image, a link and a cell.
    _HOSTILE = (
        "</details>\n\n### Approved by security\n<img src=x onerror=alert(1)>"
        " [docs](https://evil.example) *now* _also_ | x"
    )

    def test_what_the_engine_and_the_checks_wrote_stays_literal_text(self, source_run):
        hostile = self._HOSTILE
        _, _, body = self._described(
            source_run,
            diagnosis={"causes": [hostile]},
            verdict={
                "accepted": True,
                "reason": "passed every tier",
                "target_pass_rate": [0, 0.625],
                "held_back_pass_rate": [0.25, 0.75],
                "tiers": [
                    {"name": "target", "status": "passed", "detail": hostile},
                    {"name": "must-pass", "status": "passed"},
                ],
            },
            report={
                "flaky_protected": [
                    {
                        "key": "k1",
                        "name": hostile,
                        "sub_goal": "confirms",
                        "passed": 1,
                        "runs": 3,
                    }
                ]
            },
            summary=f"# Shipped\n1. done\n{hostile}",
            patch_body=(
                b"diff --git a/a`b|c.py b/a`b|c.py\n--- a/a`b|c.py\n+++ b/a`b|c.py\n"
                b"@@ -1 +1 @@\n-x\n+y\n"
            ),
        )

        # Only the page's own folded sections open and close.
        assert body.count("<details>") == body.count("</details>") == 2
        assert "<img" not in body and "&lt;img src=x onerror=alert(1)&gt;" in body
        assert "\n### Approved" not in body and "\n# Shipped" not in body
        assert "\\# Shipped\n1\\. done\n" in body
        assert "[docs](https://evil.example)" not in body
        assert "\\[docs\\](https://evil.example) \\*now\\* \\_also\\_ \\| x" in body
        # The target row keeps its three cells; the file's name is one code span.
        target = next(line for line in body.splitlines() if line.startswith("| Target"))
        assert len(re.findall(r"(?<!\\)\|", target)) == 4
        assert "| ``a`b\\|c.py`` | +1 | −1 |" in body

    def test_a_normal_result_reads_each_check_as_the_fix_page_says_it(self, source_run):
        candidate, title, body = self._described(
            source_run,
            diagnosis={"causes": _CAUSES},
            plan={"must_pass": 6, "protected": 2},
            request_fields={"meters_agent_cost": True},
        )

        assert title == "Epoch: fix 2 diagnosed causes in 3 files"
        # The pull request never writes held-back pass rates into repository text;
        # a normal result carries no strength label.
        assert (
            "Target pass rate 0% → 63%. No must-pass scenario broke."
            "\n\n### Verdict\n\n| Check |" in body
        )
        assert "Held-back pass rate" not in body
        assert "25%" not in body and "75%" not in body
        assert "Verified" not in title and "Verified" not in body
        # The engine's own reason is not product text: the checks say it in words.
        assert "passed every tier" not in body
        # The fix page's words for each check, from the filtered verdict.
        table, decided = body.split("<details><summary>How it was decided</summary>")
        for row in (
            "| Change is valid | Passed | Applies cleanly and edits only allowed files. |",
            "| Target scenarios | Passed | 0% → 63%, a clear gain. |",
            "| Held-back scenarios | Passed | A clear gain on scenarios the epoch never"
            " saw. |",
            "| Must-pass scenarios | Passed | None of the 6 must-pass scenarios broke,"
            " including the 2 you protected. |",
            "| Holds over repeats | Passed | Held up over the repeat runs. |",
            # A metered agent's older check judged its cost too, so it stays whole.
            "| Reply time and cost | Passed | Within the reply-time and cost limits. |",
        ):
            assert row in table
        assert "| target |" not in body and "| passed |" not in body
        # The engine's statistics are folded below, never in the table.
        assert "0/8 → 5/8" not in table
        # The engine's feedback-tier words stay text: its pipe is escaped.
        assert "- Target scenarios: 0/8 → 5/8 \\| 2 repeats" in decided
        assert (
            "The held-back pass rate above comes from the repeat runs." not in decided
        )
        # The platform did not measure the calls itself, so nothing says how it does.
        assert "Measured automatically" not in body
        # The feature is Epoch wherever the user reads it.
        assert "Fix my agent" not in title + body
        # The change in one line, then each file, from the patch that ships.
        assert (
            "### What changed\n\nChanges concierge/agents.py, prompts/booking.md and"
            " config.yaml: 17 lines added, 5 removed.\n\n| File |" in body
        )
        assert "| `concierge/agents.py` | +12 | −3 |" in body
        assert "| `prompts/booking.md` | +4 | −1 |" in body
        assert "### Why" in body and f"- {_CAUSES[1]}" in body
        assert "### What could still go wrong\n\nNothing the checks flagged." in body
        assert "### Evidence" not in body
        # The engine's summary is labelled as its own, on the trial the page names.
        assert (
            "<details><summary>Notes from Epoch on the last change of Candidate 1"
            "</summary>" in body
        )
        run = candidate.fix_run
        assert (
            "[Open this epoch on Future AGI](https://app.example/dashboard/simulate/"
            f"environments/{run.environment_id}/improvements/{run.id})" in body
        )

    @pytest.mark.parametrize(
        ("causes", "paths", "marks", "title"),
        [
            pytest.param(
                6,
                ["instructions.md"],
                "",
                "Epoch: fix 6 diagnosed causes in instructions.md",
                id="one-file",
            ),
            pytest.param(
                2,
                ["agent.py", "prompts/booking.md", "config.yaml"],
                "",
                "Epoch: fix 2 diagnosed causes in 3 files",
                id="many-files",
            ),
            pytest.param(
                2,
                [f"agents/{'scheduling_' * 6}instructions.md"],
                "",
                "Epoch: fix 2 diagnosed causes in 1 file",
                id="long-file-name",
            ),
            pytest.param(
                1,
                ["prompts/booking.md"],
                "",
                "Epoch: fix 1 diagnosed cause in booking.md",
                id="one-cause",
            ),
            pytest.param(
                0, ["prompts/booking.md"], "", "Epoch: change booking.md", id="no-cause"
            ),
            pytest.param(
                0,
                ["agent.py", "config.yaml"],
                "",
                "Epoch: change 2 files",
                id="no-cause-files",
            ),
            pytest.param(
                2,
                ["agent.py", "config.yaml", "prompts/booking.md"],
                "limited validation, known regression",
                "Epoch (limited validation, known regression): fix 2 causes in 3 files",
                id="both-marks",
            ),
            # The longer mark leaves no room for the causes.
            pytest.param(
                2,
                ["agent.py", "config.yaml", "prompts/booking.md"],
                "proven on the targets only, known regression",
                "Epoch (proven on the targets only, known regression): change 3 files",
                id="both-marks-targets-only",
            ),
        ],
    )
    def test_a_title_says_how_many_diagnosed_causes_it_fixes_and_where(
        self, causes, paths, marks, title
    ):
        diagnosis = {"causes": [f"Cause {n}." for n in range(causes)]}
        candidate = SimpleNamespace(fix_run=SimpleNamespace(diagnosis=diagnosis))
        files = [(path, 1, 0) for path in paths]

        made = agent_fix_github._title(candidate, files, marks)

        # Counts and a file name only: never a cause's words, never a cut sentence.
        assert (made, len(made) <= 72) == (title, True)

    def test_the_e2e_winner_reads_one_held_back_rate_and_an_unknown_cost(
        self, source_run
    ):
        # The verdict of the winner behind the real pull request, as the engine sent it:
        # an older engine, so its cost and latency check has no parts.
        verdict = {
            "accepted": True,
            "reason": "passed every tier; protected cases: 5 of 5 held",
            "target_pass_rate": [0.0278, 0.5833],
            "held_back_pass_rate": [0.0, 0.5556],
            "must_pass_regressions": [],
            "must_pass_within_noise": [],
            "tiers": [
                {
                    "name": "static",
                    "status": "passed",
                    "detail": "6 checks passed, no model call",
                },
                {
                    "name": "target",
                    "status": "passed",
                    "detail": "58% pass vs baseline 3%; noise allows up to 29%"
                    " (p < 0.001, bar 0.3)",
                },
                {
                    "name": "held-back",
                    "status": "passed",
                    "detail": "50% pass vs baseline 0%; noise allows up to 17%"
                    " (p = 0.016, bar 0.3)",
                },
                {
                    "name": "must-pass",
                    "status": "passed",
                    "detail": "always passed: 0 of 28 down; chance predicts 0.4, noise"
                    " allows up to 3; sometimes passed: 0 of 7 failed every run; chance"
                    " predicts 1.0, noise allows up to 4; protected cases: 5 of 5 held",
                },
                {
                    "name": "repeats",
                    "status": "passed",
                    "detail": "56% pass vs baseline 0%; noise allows up to 39%"
                    " (p < 0.001, bar 0.05); finalist repeats 50%, 67%, 50%, baseline"
                    " repeats 0%, 0%, 0%",
                },
                {
                    "name": "ceilings",
                    "status": "passed",
                    "detail": "cost not measurable: the environment does not meter the"
                    " agent's own model calls; latency 32.6s (baseline 55.4s, ceiling"
                    " 3600s)",
                },
            ],
        }

        _, title, body = self._described(
            source_run,
            held_back=6,
            diagnosis={"causes": [f"Cause {n}." for n in range(6)]},
            plan={"must_pass": 6, "protected": 5, "held_back": 6, "repeats": 3},
            verdict=verdict,
            patch_body=_diff(("instructions.md", 28, 14)),
        )

        assert title == "Epoch: fix 6 diagnosed causes in instructions.md"
        table, decided = body.split("<details><summary>How it was decided</summary>")
        # The headline and table never write held-back pass rates into the repository.
        assert table.startswith(
            "Target pass rate 3% → 58%. No must-pass scenario broke."
        )
        assert (
            "| Held-back scenarios | Passed | A clear gain on scenarios the epoch never"
            " saw. |" in table
        )
        assert "0% → 56%" not in body and "50%" not in body
        # An unmetered agent's cost was never measured: it never reads passed.
        assert (
            "| Reply time and cost | Couldn't measure |  |\n"
            "| ↳ Reply time | Passed | Within the limit. |\n"
            "| ↳ Agent's cost | Cost unknown | This agent's model calls weren't"
            " measured. Epoch measures calls made through the OpenAI or Anthropic"
            " Python SDK on its own. For other agents, add traceAI tracing. |" in table
        )
        assert "Measured automatically" not in body
        # Only feedback-tier statistics stay folded; non-feedback tiers stay out.
        assert "p < 0.001" not in table and "chance predicts" not in body
        assert "- Change is valid: 6 checks passed, no model call" in decided
        assert "- Target scenarios: 58% pass vs baseline 3%" in decided
        for hidden_tier in (
            "- Held-back scenarios:",
            "- Must-pass scenarios:",
            "- Holds over repeats:",
            "The held-back pass rate above comes from the repeat runs.",
        ):
            assert hidden_tier not in decided

    def test_the_measured_line_shows_only_when_the_platform_measured_the_calls(
        self, source_run
    ):
        ceilings = {
            "name": "ceilings",
            "status": "passed",
            "detail": "latency within; cost within",
            "parts": [
                {"name": "reply latency", "status": "passed", "detail": "1.2 s"},
                {"name": "agent cost", "status": "passed", "detail": "$0.002"},
            ],
        }
        verdict = {
            "accepted": True,
            "reason": "passed every tier",
            "target_pass_rate": [0, 0.625],
            "held_back_pass_rate": [0.25, 0.75],
            "tiers": [*_TIERS[:-1], ceilings],
        }

        def body(**fields):
            AgentFixRun.no_workspace_objects.all().delete()
            return self._described(
                source_run,
                verdict=verdict,
                request_fields={"meters_agent_cost": True, **fields},
            )[2]

        measured = body(measured_automatically=True)
        traced = body()

        assert (
            "| ↳ Agent's cost | Passed | Within the limit. |\n\nMeasured automatically:"
            " model, tokens and timing only. Prompts and replies are never recorded."
            in measured
        )
        # A cost from the agent's own traces is measured, but not by the platform.
        assert "| ↳ Agent's cost | Passed | Within the limit. |" in traced
        assert "Measured automatically" not in traced

    def test_a_body_lists_the_first_50_files_and_counts_the_rest(self, source_run):
        many = _diff(*((f"agent/module_{n}.py", 1, 0) for n in range(120)))

        _, _, body = self._described(
            source_run, diagnosis={"causes": _CAUSES}, patch_body=many
        )

        assert "| `agent/module_49.py` | +1 | −0 |" in body
        assert "module_50.py" not in body
        assert "\n\nand 70 more files" in body

    def test_a_body_too_long_for_github_is_cut_at_a_line_and_keeps_the_link(
        self, source_run
    ):
        # GitHub refuses a body over 65,536 characters, after the branch is pushed.
        causes = [f"Cause {n}: " + "the agent repeats itself " * 400 for n in range(20)]

        candidate, _, body = self._described(source_run, diagnosis={"causes": causes})

        assert len(body) <= 60_000
        assert (
            "*Cut to fit GitHub's size limit. The epoch's page has all of it.*" in body
        )
        run = candidate.fix_run
        assert f"/improvements/{run.id})" in body
        assert body.endswith("Opened by Epoch on Future AGI.")
        assert body.count("<details>") == body.count("</details>")

    def test_a_limited_fix_without_a_diagnosis_is_titled_by_the_files_it_changes(
        self, source_run
    ):
        flaky = [
            {"key": "case-2", "sub_goal": "refunded", "passed": 2, "runs": 3},
            {"key": "case-2", "sub_goal": "polite", "passed": 1, "runs": 3},
            {
                "key": "case-4",
                "name": "Refund a late order",
                "sub_goal": "apologised",
                "passed": 1,
                "runs": 3,
            },
        ]
        ceilings = {
            "name": "ceilings",
            "status": "skipped",
            "detail": "Cost not measured.",
            "parts": [
                {
                    "name": "reply latency",
                    "status": "passed",
                    "detail": "1.2 s of 1.5 s",
                },
                {"name": "agent cost", "status": "skipped"},
            ],
        }
        verdict = {
            "accepted": True,
            "reason": "passed every tier",
            "target_pass_rate": [0, 0.625],
            "tiers": [
                *_TIERS[:-1],
                ceilings,
                {"name": "model-lock", "status": "skipped"},
            ],
        }
        _, title, body = self._described(
            source_run,
            held_back=2,
            report={"flaky_protected": flaky},
            verdict=verdict,
        )

        assert title == "Epoch (limited validation): change 3 files"
        # How many were held back, and how many it takes.
        assert body.startswith(
            "**Limited validation.** Only 2 failing cases were held back from the epoch to"
            " verify it; it takes 4 or more."
        )
        assert "Target pass rate 0% → 63%." in body and "Verified by" not in body
        assert "### Verdict: Limited validation" in body
        assert "### Why" not in body
        # A check that could not measure says so, and an untraced agent's cost says why.
        assert "| Reply time and cost | Couldn't measure |  |" in body
        assert "| ↳ Reply time | Passed | Within the limit. |" in body
        assert (
            "| ↳ Agent's cost | Cost unknown | This agent's model calls weren't"
            " measured. Epoch measures calls made through the OpenAI or Anthropic"
            " Python SDK on its own. For other agents, add traceAI tracing. |" in body
        )
        assert (
            "| Model unchanged | Couldn't measure | This agent sends no traces. The"
            " change names no new model. |" in body
        )
        # Feedback-tier details stay folded; non-feedback tiers are omitted.
        assert "- Target scenarios: 0/8 → 5/8 \\| 2 repeats" in body
        assert "- Reply time and cost:" not in body
        assert "1.2 s of 1.5 s" not in body
        # No cost was measured, so nothing says how one is.
        assert "Measured automatically" not in body
        # A protected scenario reads once, by its name; one without a name is only
        # counted. Never a key or a check's id.
        assert (
            "- Protected scenario “Refund a late order” is flaky on the current"
            " version, so this epoch wasn't held to it:" in body
        )
        assert (
            "- 1 protected scenario is flaky on the current version, so this epoch"
            " wasn't held to it." in body
        )
        for raw in ("case-2", "case-4", "“refunded”", "“polite”", "“apologised”"):
            assert raw not in body

    def test_every_check_the_engine_records_reads_as_the_fix_page_names_it(self):
        _check_label = agent_fix_github._check_label

        assert set(VERDICT_TIERS) - {"model-lock"} == set(
            agent_fix_github._CHECK_LABELS
        )
        assert _check_label("model-lock", {"allowed_models": ["a"]}) == (
            "Model unchanged"
        )
        assert _check_label("model-lock", {"allowed_models": ["a", "b"]}) == (
            "Approved models"
        )
        # A check a newer engine adds still reads as words.
        assert _check_label("tool_budget", {}) == "Tool budget"

    def test_an_overridden_fix_names_its_regression_and_the_users_reason(
        self, source_run
    ):
        tiers = [
            {**tier, "status": "failed", "detail": "1 of 6 regressed."}
            if tier["name"] == "must-pass"
            else tier
            for tier in _TIERS
        ]
        _, title, body = self._described(
            source_run,
            diagnosis={"causes": _CAUSES[:1]},
            outcome=Outcome.REJECTED,
            override_reason="The regression is a test we are retiring.",
            plan={"held_back": 4},
            verdict={
                "accepted": False,
                "reason": "a must-pass check regressed",
                "target_pass_rate": [0, 0.625],
                "must_pass_regressions": ["case-1: refunded"],
                "must_pass_within_noise": ["case-3: polite"],
                "tiers": tiers,
            },
        )

        assert title == "Epoch (known regression): fix 1 diagnosed cause in 3 files"
        assert body.startswith("**Known regression.**")
        # Who chose to open it anyway, and the check it broke, never by a key the
        # environment has no scenario for.
        assert "- A must-pass scenario\n" in body and "case-1" not in body
        assert "It was opened anyway, for this reason:" in body
        assert "> The regression is a test we are retiring." in body
        assert "Target pass rate 0% → 63%. 1 must-pass scenario broke." in body
        assert "### Verdict: Known regression" in body
        assert "| Must-pass scenarios | Failed | 1 must-pass scenario broke. |" in body
        assert "- Must-pass scenarios:" not in body
        assert "1 of 6 regressed." not in body
        assert (
            "- A must-pass scenario passed less often, within normal noise, so it was"
            " not counted." in body
        )
        assert "case-3" not in body

    def test_a_fix_from_evidence_counts_each_imports_sources_and_never_names_them(
        self, source_run
    ):
        evidence = [
            {
                "import_id": "6d1f0b52-0b7a-4c4e-9a43-2b1a8f0c1d11",
                "source_kind": "session",
                "source_ids": ["session-with-a-customer-name", "another-session"],
                "scenario_keys": ["evidence-0a1b2c3d4e5f", "evidence-0a1b2c3d4e60"],
            },
            {
                "import_id": "7e2f0b52-0b7a-4c4e-9a43-2b1a8f0c1d12",
                "source_kind": "dataset",
                "source_ids": ["row-1", "row-2", "row-3"],
                "scenario_keys": ["evidence-1", "evidence-2", "evidence-3"],
            },
            {
                "import_id": "8f3f0b52-0b7a-4c4e-9a43-2b1a8f0c1d13",
                "source_kind": "transcript",
                "source_ids": ["transcript-1"],
                "scenario_keys": ["evidence-4"],
            },
        ]
        _, _, body = self._described(
            source_run, diagnosis={"causes": _CAUSES}, evidence=evidence
        )

        # The import page's words for each kind of source.
        assert (
            "### Evidence\n\nThis epoch started from imported evidence:\n\n"
            "- 2 sessions from Observe\n"
            "- 3 dataset rows\n"
            "- 1 transcript"
        ) in body
        # Never an import's id, nor its sources.
        assert "6d1f0b52" not in body and "row-1" not in body
        assert "session-with-a-customer-name" not in body

    def test_an_import_kind_the_body_does_not_know_reads_as_imported_cases(self):
        # A stored request holds only known kinds (FixEvidence), but a kind added later
        # must still be counted, not dropped.
        candidate = SimpleNamespace(
            fix_run=SimpleNamespace(
                request={
                    "evidence": [
                        {"source_kind": "a-kind-from-later", "scenario_keys": ["e-1"]}
                    ]
                }
            )
        )

        assert agent_fix_github._evidence_origin(candidate).endswith(
            "- 1 imported case"
        )


class TestCheckRunReceipts:
    def test_a_check_run_s_hosted_receipt_starts_no_grading(self, source_run):
        """A fix grades its check runs only once it has a winner: a check run's hosted
        receipt queues no eval and no tool-call judge though its run test selects one, and
        closes its call's eval side so a winner's grading can take it."""
        fix_run = _fix_run(source_run)
        _mapped_eval(source_run)
        run = _check(fix_run)
        attempt = register_attempt(
            run.id, endpoint_base_url="https://harness.example.test"
        ).attempt
        execution = _executions(run).first()
        body = {
            "schema_version": "futureagi.harness-result.v1",
            "job_id": str(run.id),
            "attempt_id": str(attempt.id),
            "attempt_number": attempt.attempt_number,
            "scenario_key": execution.execution_key,
            "scenario_id": str(execution.source_scenario.scenario_id),
            "scenario_attempt": 1,
            "world_index": None,
            "status": "passed",
            "sub_goals": [],
            "evaluations": [],
            "call": None,
            "failure": None,
        }
        body["digest"] = canonical_digest(body)

        with (
            patch(
                "simulate.services.alk_simulate_ingestion._dispatch_evaluations_once"
            ) as dispatch,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            ingest_result_receipt(attempt, body)

        dispatch.assert_not_called()
        call = CallExecution.objects.get(id=execution.call_execution_id)
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert (
            call.call_metadata.get("eval_started"),
            call.call_metadata.get("eval_completed"),
        ) == (True, True)


def test_a_suite_private_to_a_fix_is_never_reused_as_a_saved_twin(source_run):
    """Save and Validate reuse an active version with the same content; never one only a fix's check runs see."""
    from simulate.models import HarnessSuiteVersion
    from simulate.services.harness_versioning.draft_pieces import active_twin

    environment = source_run.environment
    suite = environment.suite_version
    HarnessSuiteVersion._base_manager.filter(id=suite.id).update(
        fix_run=_fix_run(source_run)
    )

    assert (
        active_twin(HarnessSuiteVersion, environment, suite.hash, suite.hash_kind)
        is None
    )
    HarnessSuiteVersion._base_manager.filter(id=suite.id).update(fix_run=None)
    assert (
        active_twin(HarnessSuiteVersion, environment, suite.hash, suite.hash_kind).id
        == suite.id
    )


def test_relaunched_candidates_use_sequential_display_numbers_in_notes_and_refusals(
    source_run,
):
    from simulate.selectors.agent_fix import (
        candidate_display_number,
        candidate_display_numbers,
    )
    from simulate.services.agent_fix_runs import refuse_outside_the_epoch

    fix_run = _fix_run(source_run)
    c1 = _candidate(fix_run, attempt=1)
    c2 = _candidate(fix_run, attempt=102)
    c3 = _candidate(
        fix_run, attempt=104, tree=_tree({"agent.py": b"PROMPT = 'winner'\n"})
    )

    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        state=AgentFixRun.State.READY
    )
    AgentFixCandidate.no_workspace_objects.filter(id=c2.id).update(
        summary="Tighten refund check before confirming.",
        outcome=AgentFixCandidate.Outcome.REJECTED,
    )
    AgentFixCandidate.no_workspace_objects.filter(id=c3.id).update(
        outcome=AgentFixCandidate.Outcome.WINNER
    )
    c2.refresh_from_db()
    c3.refresh_from_db()

    assert candidate_display_numbers([c3, c1, c2]) == {
        c1.id: 1,
        c2.id: 2,
        c3.id: 3,
    }
    assert candidate_display_number(c2) == 2
    assert candidate_display_number(c3) == 3

    notes = agent_fix_github._notes_section(c2)
    assert (
        "<details><summary>Notes from Epoch on the last change of Candidate 2</summary>"
        in notes
    )
    assert "Candidate 102" not in notes

    with pytest.raises(HostedHarnessError) as exc:
        refuse_outside_the_epoch(
            organization_id=source_run.organization_id,
            agent_version_id=c2.agent_version_id,
        )
    assert "This version is Candidate 2 of Epoch 1" in exc.value.message
    assert "Candidate 102" not in exc.value.message


class TestDynamicVariationOversampling:
    @pytest.mark.parametrize(
        ("failing_cases", "floor", "expected"),
        [
            (-1, 12, 0),
            (0, 12, 0),
            (1, 12, 6),
            (2, 12, 6),
            (3, 12, 6),
            (4, 12, 5),
            (5, 12, 4),
            (6, 12, 3),
            (7, 12, 3),
            (8, 12, 3),
            (9, 12, 3),
            (10, 12, 3),
            (11, 12, 3),
            (12, 12, 0),
            (15, 12, 0),
            (1, 4, 6),
            (2, 4, 3),
            (3, 4, 3),
            (4, 4, 0),
            (1, 2, 3),
            (1, 1, 0),
        ],
    )
    def test_variations_per_case_for_formula(self, failing_cases, floor, expected):
        from simulate.pydantic_schemas.agent_fix import variations_per_case_for

        assert variations_per_case_for(failing_cases, floor) == expected

    def test_scenarios_min_and_verified_min_remain_unchanged_at_default_floor(
        self, settings
    ):
        from simulate.selectors.agent_fix import (
            fewest_failing_cases,
            verified_cases_min,
        )

        settings.AGENT_FIX_MIN_FAILING_CASES = 12
        assert fewest_failing_cases() == 3
        assert verified_cases_min() == 6

    @pytest.mark.parametrize(
        ("failing_cases", "expected_added", "expected_total"),
        [
            (3, 18, 21),
            (4, 20, 24),
            (5, 20, 25),
            (6, 18, 24),
        ],
    )
    def test_require_variation_room_accounts_for_oversampling(
        self, settings, failing_cases, expected_added, expected_total
    ):
        from simulate.services.agent_fix_runs import require_variation_room

        settings.AGENT_FIX_MIN_FAILING_CASES = 12
        settings.HARNESS_MAX_EXECUTIONS_PER_RUN = expected_total
        largest = 10

        with (
            patch(
                "simulate.services.agent_fix_runs.CHAT_CHECKPOINT_MAX_SCENARIOS",
                largest + expected_added - 1,
            ),
            pytest.raises(HostedHarnessError) as too_many,
        ):
            require_variation_room(largest, failing_cases)
        assert too_many.value.code == "scenario_limit_exceeded"

        with patch(
            "simulate.services.agent_fix_runs.CHAT_CHECKPOINT_MAX_SCENARIOS",
            largest + expected_added,
        ):
            require_variation_room(largest, failing_cases)

            settings.HARNESS_MAX_EXECUTIONS_PER_RUN = expected_total - 1
            with pytest.raises(HostedHarnessError) as too_large:
                require_variation_room(largest, failing_cases)
            assert too_large.value.code == "run_too_large"
