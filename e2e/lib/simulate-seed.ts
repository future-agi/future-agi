import { randomBytes } from 'node:crypto';
import { runDocker } from './docker-command';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { zipSync } from 'fflate';
import { E2E } from './env';

/**
 * Seeds `CallExecution` rows for the agent-definition-scoped call-log screen
 * (`simulate/agent-definitions/{id}/versions/{id}/call-executions/`), the one
 * consumer of `CursorGridPagination` backed by a plain DRF
 * `PageNumberPagination` view instead of the cursor list contract (see
 * `getListPagerState`'s `hasCursorContract` comment in
 * `frontend/src/sections/projects/LLMTracing/listPagerState.js`).
 *
 * There is no REST path that creates a *completed* `CallExecution` with
 * non-empty `eval_outputs` (the view's own filter —
 * `AgentVersionCallExecutionView.get`, `futureagi/simulate/views/agent_version.py`)
 * short of actually running a voice/chat simulation through Temporal + a
 * provider (LiveKit/Vapi/Retell) or the chat-sim mock path — infrastructure
 * this harness does not stand up. Instead this creates the row chain
 * (`AgentDefinition` -> `AgentVersion` -> `Scenarios` -> `RunTest` ->
 * `TestExecution` -> N `CallExecution`) directly through the real Django ORM,
 * executed inside the running backend container. Field requirements are
 * pinned off `futureagi/simulate/tests/test_call_execution_action_scope.py`,
 * an existing backend test that builds the same chain by hand for the same
 * reason (no create-call-execution API to call instead).
 *
 * Scoped per-call: every row belongs to the caller's own `organizationId` /
 * `workspaceId`, so parallel workers each seeding their own actor never share
 * state. Requires the Docker CLI and the selected stack's running Django
 * service (`backend` on Distributed, `app` on Standalone). Set
 * `SIMULATE_SEED_CONTAINER` to explicitly override the container name.
 */
export interface CallExecutionSeed {
  agentDefinitionId: string;
  agentVersionId: string;
  callExecutionCount: number;
}

const SEED_SCRIPT = `
import json
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from simulate.models import AgentDefinition, AgentVersion, RunTest, Scenarios
from simulate.models.test_execution import CallExecution, TestExecution


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    count = int(os.environ.get("SEED_CALL_COUNT", "12"))
    suffix = os.environ["SEED_SUFFIX"]

    agent_definition = AgentDefinition.objects.create(
        agent_name=f"e2e-pag5-agent-{suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        description="e2e PAG-05 seed: non-cursor call-log pager",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    agent_version = AgentVersion.objects.create(
        agent_definition=agent_definition,
        organization=organization,
        workspace=workspace,
        description=f"e2e PAG-05 seed version {suffix}",
        commit_message="e2e PAG-05 seed",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    scenario = Scenarios.objects.create(
        name=f"e2e-pag5-scenario-{suffix}",
        description="e2e PAG-05 seed scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name=f"e2e-pag5-run-{suffix}",
        description="e2e PAG-05 seed run",
        agent_definition=agent_definition,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    test_execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=count,
        agent_definition=agent_definition,
    )
    for _ in range(count):
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            agent_version=agent_version,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            eval_outputs={"e2e_seed_check": {"output_bool": True}},
        )
    print(json.dumps({
        "agentDefinitionId": str(agent_definition.id),
        "agentVersionId": str(agent_version.id),
        "callExecutionCount": count,
    }))


main()
`;

type DockerRow = [name: string, ports: string, project: string, service: string];

const CONTAINER_FORMAT = '{{.Names}}\t{{.Ports}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.service"}}';

function runningContainers(): string {
  return runDocker('Find running seed containers', ['ps', '--format', CONTAINER_FORMAT], { timeout: 30_000 });
}

/**
 * Names the backend container to seed through.
 *
 * Distributed, Standalone and attached stacks can coexist, so a guessed
 * container name can seed the wrong database or name a service that does not
 * exist. Resolve the Postgres publishing E2E_PG_URL's port, then require one
 * running backend/app service with that exact compose-project label. Docker
 * names (including custom names and replica suffixes) are not scope evidence.
 */
export function resolveBackendContainer(
  pgUrl = E2E.pgUrl,
  override = process.env.SIMULATE_SEED_CONTAINER,
  listContainers: () => string = runningContainers,
): string {
  if (override) return override;

  const pgPort = new URL(pgUrl).port || '5432';
  const rows = listContainers().trim().split('\n').filter(Boolean)
    .map((line) => line.split('\t') as DockerRow);
  const postgres = rows.filter(([, ports, , service]) =>
    service === 'postgres' && (ports ?? '').includes(`:${pgPort}->`));
  if (postgres.length !== 1 || !postgres[0][2]) {
    throw new Error(
      `simulate seed: expected exactly one running compose Postgres on port ${pgPort} `
      + '(from E2E_PG_URL) with a project label. Bring the stack up, or set '
      + 'SIMULATE_SEED_CONTAINER to the backend container to seed through.',
    );
  }

  const project = postgres[0][2];
  const runtimes = rows.filter(([name, , candidateProject, service]) =>
    name && candidateProject === project && (service === 'backend' || service === 'app'));
  if (runtimes.length !== 1) {
    throw new Error(
      `simulate seed: Postgres on port ${pgPort} belongs to compose project "${project}", but `
      + `expected exactly one running backend/app service, found ${runtimes.length}. `
      + 'Set SIMULATE_SEED_CONTAINER to override.',
    );
  }
  return runtimes[0][0];
}

/** Copies a seed script into the backend container, runs it there with `env`, and
 *  parses the JSON line it prints last. */
export function runSeedScript(container: string, scriptPath: string, name: string, env: Record<string, string>, timeout?: number): unknown {
  runDocker(`Copy ${name} to ${container}`, ['cp', scriptPath, `${container}:/tmp/${name}`], { timeout: 30_000 });
  const operation = env.SEED_OPERATION ? `${name} (${env.SEED_OPERATION})` : name;
  const stdout = runDocker(`Run ${operation} in ${container}`, ['exec',
    ...Object.entries(env).flatMap(([key, value]) => ['-e', `${key}=${value}`]),
    container, 'sh', '-c',
    `cd /app/backend && PYTHONPATH=/app/backend python /tmp/${name}`,
  ], { timeout });
  return JSON.parse(stdout.trim().split('\n').pop() ?? '');
}

/** Ship the entry point and its source fixture together as one executable Python zip. */
export function runEnvironmentScript(container: string, main: string, name: string, env: Record<string, string>): unknown {
  const dir = mkdtempSync(join(tmpdir(), 'e2e-environment-'));
  try {
    const path = join(dir, name);
    writeFileSync(path, zipSync({
      '__main__.py': Buffer.from(main),
      'fixture_github_source.py': readFileSync(new URL('./fixture_github_source.py', import.meta.url)),
    }, { level: 0 }));
    return runSeedScript(container, path, name, env);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

export function seedSuffix(): string {
  return `${Date.now().toString(36)}-${randomBytes(3).toString('hex')}`;
}

/** A failed historical task with no entries in the caller's empty Observe project. */
export function seedFailedEvalTask(opts: {
  projectId: string; organizationId: string; workspaceId: string; taskName: string;
}): { taskId: string } {
  return runSeedScript(
    resolveBackendContainer(),
    fileURLToPath(new URL('./harness_eval_task_seed.py', import.meta.url)),
    `eval-task-seed-${seedSuffix()}.py`,
    { SEED_PROJECT_ID: opts.projectId, SEED_ORG_ID: opts.organizationId,
      SEED_WORKSPACE_ID: opts.workspaceId, SEED_TASK_NAME: opts.taskName },
  ) as { taskId: string };
}

export function seedCallExecutions(opts: {
  organizationId: string;
  workspaceId: string;
  count?: number;
}): CallExecutionSeed {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-pag5-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `seed-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_WORKSPACE_ID: opts.workspaceId,
      SEED_SUFFIX: suffix,
      SEED_CALL_COUNT: String(opts.count ?? 12),
    }) as CallExecutionSeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

export interface SimulateListRow { id: string; name: string }
type AgentTypeRows = { voice: SimulateListRow; chat: SimulateListRow };

/** A voice and a chat scenario, each linked to its own simulation in the actor's workspace. */
export function seedAgentTypeLists(opts: { organizationId: string; workspaceId: string }) {
  const suffix = seedSuffix();
  const search = `e2e-sim2-${suffix}`;
  const rows = runSeedScript(
    resolveBackendContainer(),
    fileURLToPath(new URL('./agent_type_list_seed.py', import.meta.url)),
    `agent-type-list-${suffix}.py`,
    { SEED_ORG_ID: opts.organizationId, SEED_WORKSPACE_ID: opts.workspaceId, SEED_NAME: search },
  ) as {
    scenario: AgentTypeRows;
    run: AgentTypeRows;
    executions: { belowMinimum: string; atMinimum: string; analysed: string };
    analysis: { summary: string; heading: string; recommendation: string };
  };
  return { ...rows, search };
}

/** A built, versioned Environment and the ids of its default pairing. */
export interface HarnessEnvironmentSeed {
  environmentId: string;
  agentVersionId: string;
  environmentVersionId: string;
  suiteVersionId: string;
  /** Every scenario key, in number order: the refunds, then the lookups. */
  scenarioKeys: string[];
  refundKeys: string[];
  lookupKeys: string[];
  /** With `trial`: the finished run and its one trial. With `chatCalls`: the finished run of chat calls. */
  runTestId?: string;
  testExecutionId?: string;
  callExecutionId?: string;
  /** With `chatCalls`: each call's id by its scenario key. */
  callIds?: Record<string, string>;
  /** With `chatEval`: the run's live eval config. */
  evalConfigId?: string;
  /** With `harnessManagedEval`: the harness-managed result column bound via `_get_or_create_harness_eval_config`. */
  harnessManagedEvalConfigId?: string;
  /** With `pendingCheck`: the queued re-check the pairing waits for. */
  pendingCheckJobId?: string;
  /** With `completedRuns`: completed child runs visible to recent_runs, runs/, and history/. */
  completedRuns?: CompletedRunSeedResult[];
  /** With `batches`: seeded HarnessScenarioBatch provenance containers. */
  batches?: ScenarioBatchSeedResult[];
}

export type TrialOutcomeSeed =
  | "passed"
  | "failed"
  | "inconclusive"
  | { outcome: "passed" | "failed" | "inconclusive"; comparable?: boolean };

export interface CompletedRunSeedInput {
  outcomes: Record<string, TrialOutcomeSeed[]>;
  minutesAgo?: number;
}

export interface CompletedRunSeedResult {
  runId: string;
  testExecutionId: string;
}

export interface ScenarioBatchSeedInput {
  source: "derived" | "manual" | "chat" | "extend" | "rebuild" | "session" | "transcript" | "dataset" | "epoch";
  label?: string;
  keys: string[];
  minutesAgo?: number;
}

export interface ScenarioBatchSeedResult {
  batchId: string;
  source: string;
  label: string;
  keys: string[];
}

/**
 * Seeds an Environment as a finished build leaves it, then versions it with the
 * real backfill: agent, environment and suite versions, suite members and, when
 * `certified`, the pairing's certified bundle (every check passed, both tools
 * certified). Uncertified, the pairing has no bundle and its first check is a
 * validation. `productionOnly` names a tool the contract says reaches production.
 * `failedCheck` names an action an uncertified pairing's last validation failed on,
 * leaving its bundle failed by that check. `pendingCheck` starts a re-check of an
 * uncertified pairing whose workflow never starts, so the pairing stays validating.
 * Refund scenarios use `lookup_order` and `issue_refund`; lookups use only
 * `lookup_order`. See e2e/lib/harness_environment_seed.py.
 */
export interface HarnessEnvironmentSeedOptions {
  organizationId: string;
  workspaceId: string;
  refunds?: number;
  lookups?: number;
  certified?: boolean;
  /** Refuse source acquisition before a sandbox can settle a validation. */
  refuseSourceAtLaunch?: boolean;
  productionOnly?: 'lookup_order' | 'issue_refund';
  failedCheck?: 'lookup_order' | 'issue_refund';
  pendingCheck?: boolean;
  /** The default pair's proofs by key; without it every case is proved. A key left out has no proof. */
  proofs?: Record<string, Record<string, unknown>>;
  /** Keys archived with their content kept. */
  archived?: string[];
  /** The refunds include a world actor with no channel (Dana Brooks). */
  actors?: boolean;
  /** One finished trial; the string variants pick its World changes (see harness_environment_seed.py). */
  trial?: boolean | 'fault' | 'actor' | 'duplicate' | 'refused';
  /** The contract's tools with their fields: inputs, units and what each returns. */
  toolDetail?: boolean;
  // Two separately wired workers and what ALK sealed for them: a tool proxy holding their limits, no door in front of
  // the tool service, or, as an old seal, nothing.
  workers?: 'sealed' | 'not_fronted' | 'old_seal';
  // Each refund case gives the refund worker a budget, so the case relies on that worker.
  refundWorkerBudget?: boolean;
  /**
   * A finished run with one completed chat call per item, the n-th on the n-th scenario (refunds first): its
   * transcript is the customer's line then `reply` (none at all when `reply` is null), and the run's task checks
   * ended in `outcome`. Not with `trial`. An empty list is refused.
   */
  chatCalls?: { reply: string | null; outcome: 'passed' | 'failed'; eval?: 'passed' | 'failed' | 'input_missing' }[];
  /**
   * With `chatCalls`: the run gets a live eval config named `name`, and every chat call must carry `eval`, its
   * result for that eval, stored as the eval writer stores it (`input_missing`: the eval had no input to grade).
   */
  chatEval?: { name: string };
  /** Opt-in completed child runs (HostedHarnessJob + CallExecution + HostedHarnessExecution). */
  completedRuns?: CompletedRunSeedInput[];
  /** Opt-in HarnessScenarioBatch provenance groups attached to seeded scenarios. */
  batches?: ScenarioBatchSeedInput[];
  /** Opt-in: persist kind="scenarios" HostedHarnessStageOutput so POST /scenarios/amend/ can amend the seeded suite. */
  editableScenarios?: boolean;
  /** Opt-in: scenario keys (or "@n" indices) seeded with must_pass=true in the sealed v1 suite. */
  mustPassKeys?: string[];
  /** Opt-in: use_case (Goal group) name per scenario key or "@n" index; omitted scenarios stay ungrouped. */
  useCases?: Record<string, string>;
  /** Opt-in: catalog eval names the build suggests, read back as the detail's evaluations.suggested. */
  suggestedEvals?: string[];
  /** Opt-in: bind one harness-managed result column through `_get_or_create_harness_eval_config`. */
  harnessManagedEval?: { name: string };
}

export function buildHarnessEnvironmentSeedOptions(
  opts: Omit<HarnessEnvironmentSeedOptions, 'organizationId' | 'workspaceId'>,
) {
  return {
    refunds: opts.refunds ?? 1,
    lookups: opts.lookups ?? 1,
    certified: opts.certified ?? true,
    refuse_source_at_launch: opts.refuseSourceAtLaunch ?? false,
    production_only: opts.productionOnly ?? null,
    failed_check: opts.failedCheck ?? null,
    pending_check: opts.pendingCheck ?? false,
    proofs: opts.proofs ?? null,
    archived: opts.archived ?? [],
    actors: opts.actors ?? false,
    trial: opts.trial ?? false,
    tool_detail: opts.toolDetail ?? false,
    workers: opts.workers ?? null,
    refund_worker_budget: opts.refundWorkerBudget ?? false,
    chat_calls: opts.chatCalls ?? null,
    chat_eval: opts.chatEval ?? null,
    completed_runs: opts.completedRuns
      ? opts.completedRuns.map((run) => ({
        outcomes: run.outcomes,
        ...(run.minutesAgo !== undefined ? { minutes_ago: run.minutesAgo } : {}),
      }))
      : null,
    batches: opts.batches
      ? opts.batches.map((batch) => ({
        source: batch.source,
        ...(batch.label !== undefined ? { label: batch.label } : {}),
        keys: batch.keys,
        ...(batch.minutesAgo !== undefined ? { minutes_ago: batch.minutesAgo } : {}),
      }))
      : null,
    editable_scenarios: opts.editableScenarios ?? false,
    must_pass_keys: opts.mustPassKeys ?? null,
    use_cases: opts.useCases ?? null,
    suggested_evals: opts.suggestedEvals ?? null,
    harness_managed_eval: opts.harnessManagedEval ?? null,
  };
}

export function seedHarnessEnvironment(opts: HarnessEnvironmentSeedOptions): HarnessEnvironmentSeed {
  const suffix = seedSuffix();
  return runEnvironmentScript(
    resolveBackendContainer(),
    readFileSync(new URL('./harness_environment_seed.py', import.meta.url), 'utf8'),
    `harness-seed-${suffix}.pyz`,
    {
      SEED_ORG_ID: opts.organizationId,
      SEED_WORKSPACE_ID: opts.workspaceId,
      SEED_SUFFIX: suffix,
      SEED_OPTIONS: JSON.stringify(buildHarnessEnvironmentSeedOptions(opts)),
    },
  ) as HarnessEnvironmentSeed;
}

/** The chat-cited rule `seedReviewDraft` writes into an Environment draft. */
export interface ReviewDraftSeed {
  messageId: string;
  rule: string;
  amendment: string;
}

function runReviewSeed<T>(operation: string, env: Record<string, string>): T {
  const suffix = seedSuffix();
  return runSeedScript(
    resolveBackendContainer(),
    fileURLToPath(new URL('./harness_review_seed.py', import.meta.url)),
    `review-seed-${suffix}.py`,
    { ...env, SEED_OPERATION: operation, SEED_SUFFIX: suffix },
  ) as T;
}

/**
 * Writes a rule into the Environment's draft the way a builder-chat turn does: the
 * person's message, then `record_draft` citing it, with the rule's amendment line. Run
 * it on an Environment from `seedHarnessEnvironment`. See e2e/lib/harness_review_seed.py.
 */
export function seedReviewDraft(opts: { environmentId: string; userEmail: string }): ReviewDraftSeed {
  return runReviewSeed<ReviewDraftSeed>('chat_rule', {
    SEED_ENVIRONMENT_ID: opts.environmentId,
    SEED_USER_EMAIL: opts.userEmail,
  });
}

/** The scenario `seedChatCase` adds to an Environment's suite draft. */
export interface ChatCaseSeed {
  messageId: string;
  scenarioKey: string;
  name: string;
}

/**
 * Adds a scenario to the Environment's suite draft the way a builder-chat turn does (the stack runs no
 * builder sandbox): the person's message, then `record_draft` citing it. See e2e/lib/harness_review_seed.py.
 */
export function seedChatCase(opts: { environmentId: string; userEmail: string }): ChatCaseSeed {
  return runReviewSeed<ChatCaseSeed>('chat_case', {
    SEED_ENVIRONMENT_ID: opts.environmentId,
    SEED_USER_EMAIL: opts.userEmail,
  });
}

/**
 * Stands in for the validation job's success on the Environment's live candidate set (the stack has no sandbox to
 * run it): every case's proof recorded as the gateway records a proofs file, a ready bundle with a certified sealed
 * archive for that pairing, then the job completed.
 */
export function proveCandidates(opts: { environmentId: string }): { bundleId: string } {
  return runReviewSeed<{ bundleId: string }>('prove_candidates', { SEED_ENVIRONMENT_ID: opts.environmentId });
}

function runEpochSeed<T>(operation: string, importId: string): T {
  const suffix = seedSuffix();
  return runSeedScript(
    resolveBackendContainer(),
    fileURLToPath(new URL('./evidence_epoch_seed.py', import.meta.url)),
    `epoch-seed-${suffix}.py`,
    { SEED_OPERATION: operation, SEED_IMPORT_ID: importId },
    240_000, // Landing the drafting batch alone can take 150 seconds.
  ) as T;
}

/**
 * Stands in for the builder (the stack runs no builder sandbox): the evidence import's drafting batch ends with one
 * scenario saved per case, landed through `evidence_drafts.land`, then the settled batch is forgotten. Returns the
 * case ids it drafted. See e2e/lib/evidence_epoch_seed.py.
 */
export function landEvidenceBatch(opts: { importId: string }): { drafted: string[] } {
  return runEpochSeed<{ drafted: string[] }>('land_batch', opts.importId);
}

/** The import's epoch's baseline run and its dispatch, read in the backend (the probe has no Temporal read). */
export interface EvidenceBaseline {
  jobId: string;
  runId: string;
  testExecutionId: string | null;
  state: string;
  failure: string | null;
  selected: string[] | null;
  workflow: { id: string; status: string | null };
}

export function readEvidenceBaseline(opts: { importId: string }): EvidenceBaseline {
  return runEpochSeed<EvidenceBaseline>('baseline', opts.importId);
}

/**
 * Stands in for the runner (the Standalone stack runs no simulation runner): the import's epoch's baseline run fails as one that
 * could not be scheduled, and `advance_issue_job` ends the job, as its workflow does. Fails when the job did not end.
 * See e2e/lib/evidence_epoch_seed.py.
 */
export function endEvidenceBaseline(opts: { importId: string }): {
  jobId: string; baseline: string; ending: { code: string; message: string };
} {
  return runEpochSeed('end_baseline', opts.importId);
}

/**
 * Seeds one completed chat call whose Participants record is already stored, for the Participants table flow
 * (`simulate/v3/call-executions/{id}/workers/`). The record is the shape `record_call_workers` writes
 * (`futureagi/simulate/services/harness_workers.py`): two caller turns, two declared workers, a hand-off with a tool
 * call read from a trace, a hand-off the record could not place (`relationship: unknown`), and the trial's world
 * changes with a worker's refused attempt. Built through the ORM for the same reason as `seedCallExecutions`: the
 * harness that writes these records runs in a sandbox this stack does not start.
 */
export interface ParticipantsSeed {
  environmentId: string;
  runTestId: string;
  testExecutionId: string;
  callExecutionId: string;
  traceId: string;
  // A second call the user stopped mid-call: a worker cut short as cancelled, its run's sandbox removed.
  cancelledCallExecutionId: string;
  // A third call whose refund worker, served as its own process, the harness stopped when its deadline passed.
  stoppedWorkerCallExecutionId: string;
}

const PARTICIPANTS_SEED_SCRIPT = `
import base64
import json
import os
import urllib.parse
import urllib.request
import uuid
from datetime import timedelta
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from simulate.models import AgentDefinition, HostedHarnessAttempt, HostedHarnessJob, RunTest, Scenarios
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.services.agent_setup import store_agent
from tracer.services.simulation_project import ensure_simulation_project


def at(seconds):
    return f"2026-11-05T10:00:{seconds:02d}"


def traced_source_agent(suffix):
    return {
        "schema_version": "1.0", "type": "chat", "kind": "source", "name": f"e2e_participants_{suffix}",
        "provider_ref": None,
        "behaviour": [{"id": "main", "shape": "external", "instructions": "Returns coordinator.",
                       "tools": ["get_order"], "transitions": []}],
        "tools": [{"name": "get_order", "description": "Look up an order.", "kind": "builtin",
                   "parameters": {"type": "object", "properties": {"order_id": {}}, "required": ["order_id"]},
                   "endpoint": None}],
        "model": None, "voice": None, "telephony": [], "supports": [], "direction_answer": None, "gaps": [],
        "instrumentation": "traceai", "extension": {}, "setup_hash": "sh1:" + "e" * 64,
    }


def send_span(project_id, trace_id, job_id, call_id):
    row = {
        "project_id": str(project_id), "observation_type": "agent",
        "start_time": timezone.now().strftime("%Y-%m-%d %H:%M:%S.%f"),
        "trace_id": trace_id, "id": uuid.uuid4().hex[:16], "parent_span_id": "", "name": "Returns coordinator",
        "latency_ms": 12, "status": "OK",
        "attrs_string": {"fi.simulator.call_execution_id": str(call_id)},
        "resource_attrs": {"fi.simulation.job_id": str(job_id)},
    }
    url = f"http://{os.environ['CH_HOST']}:{os.environ.get('CH_HTTP_PORT', '8123')}/?" + urllib.parse.urlencode(
        {"database": os.environ.get("CH_DATABASE", "default"), "query": "INSERT INTO spans FORMAT JSONEachRow"})
    request = urllib.request.Request(url, data=json.dumps(row).encode(), method="POST")
    user = os.environ.get("CH_USER") or os.environ.get("CH_USERNAME") or "default"
    token = base64.b64encode(f"{user}:{os.environ.get('CH_PASSWORD', '')}".encode()).decode()
    request.add_header("Authorization", f"Basic {token}")
    urllib.request.urlopen(request, timeout=30).read()


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    # A real trace id: hyphenated UUID matches collector spans.trace_id and trace.py detail reads.
    trace_id = str(uuid.uuid4())
    agent = AgentDefinition.objects.create(
        agent_name=f"e2e-participants-agent-{suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="e2e SIM participants seed",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.objects.create(
        name=f"e2e-participants-scenario-{suffix}",
        description="e2e SIM participants seed scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        status=StatusType.COMPLETED.value,
    )
    # A connected agent that sends traces: the run reads its spans from the agent's own simulation project.
    version = agent.create_version(description="", commit_message="first", status="active")
    store_agent(agent_version_id=version.id, agent=traced_source_agent(suffix), sdk_version="0.2.3")
    project = ensure_simulation_project(agent)
    run_test = RunTest.objects.create(
        name=f"e2e-participants-run-{suffix}",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    execution = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
    )
    environment = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_test=run_test,
        test_execution=execution,
        name=f"e2e-participants-env-{suffix}",
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={"source": {"kind": "archive"}, "metadata": {"name": f"e2e-participants-env-{suffix}"}},
    )
    # A built environment: its run detail shows calls rather than the build overview.
    # The contract snapshot declares the two workers, as the World & tools tab's Participants card reads them.
    contract = {"workers": [
        {"id": "order_lookup", "name": "Order-lookup worker", "tools": ["get_order", "list_refunds", "update_order_status"],
         "allowed_tools": ["get_order", "list_refunds"], "binding": "separate", "address_env": "ORDER_LOOKUP_API_URL"},
        {"id": "refund", "name": "Refund worker", "tools": ["list_refunds", "issue_refund"], "allowed_tools": [],
         "binding": "shared", "process": "refund-worker"},
    ]}
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        state=HostedHarnessJob.State.COMPLETED, current_stage="completed",
        stage_outputs=[{"kind": "contract", "data": contract}],
    )
    run = f"run-{suffix}"
    record = {
        "collected_at": at(30),
        "started_at": at(0),
        "spans_received": True,
        "collection": "complete",
        # The project its spans were read from, as record_call_workers keeps it: Participants opens a step's trace there.
        "project_id": str(project.id),
        "coordinator": {"name": "Returns coordinator"},
        "workers": [
            {"worker_id": f"{run}/order_lookup", "id": "order_lookup", "name": "Order-lookup worker",
             "observed": True, "undeclared": False, "instance_ids": ["d1"]},
            {"worker_id": f"{run}/refund", "id": "refund", "name": "Refund worker",
             "observed": True, "undeclared": False, "instance_ids": ["d2"]},
        ],
        "messages": [
            {"role": "user", "text": f"look up order {suffix}", "at": at(1)},
            {"role": "agent", "text": "order found", "at": at(5)},
            {"role": "user", "text": "now refund it", "at": at(8)},
            {"role": "agent", "text": "refund handled", "at": at(14)},
        ],
        "events": [
            {"seq": 1, "type": "delegated", "worker_id": f"{run}/order_lookup", "by": None, "delegation_id": "d1",
             "task": f"inspect order {suffix}", "at": at(2), "attribution": "reported", "trace_id": trace_id},
            {"seq": 2, "type": "tool_call", "worker_id": f"{run}/order_lookup", "delegation_id": "d1",
             "tool": "get_order", "status": "ok", "input": {"order_id": suffix}, "output": {"status": "delivered"},
             "span_id": "s2", "trace_id": trace_id, "at": at(3), "attribution": "reported"},
            {"seq": 3, "type": "returned", "worker_id": f"{run}/order_lookup", "delegation_id": "d1",
             "result": "eligible", "status": "ok", "at": at(4), "attribution": "reported"},
            {"seq": 4, "type": "delegated", "worker_id": f"{run}/refund", "by": f"{run}/order_lookup",
             "delegation_id": "d2", "relationship": "unknown", "task": "refund the order", "at": at(9),
             "attribution": "reported"},
            {"seq": 5, "type": "returned", "worker_id": f"{run}/refund", "delegation_id": "d2",
             "result": "refunded", "status": "ok", "at": at(12), "attribution": "reported"},
        ],
    }
    trial_state = {
        "state_changes": [
            {"who": "worker:order_lookup", "name": "order_lookup", "attempted": 2, "committed": 1, "refused": 1,
             "faulted": 0, "duplicate": 0, "committed_actions": ["get_order"],
             "refused_actions": [{"action": "update_order_status", "code": "not_permitted",
                                  "reason": "orders.update_status is not permitted for order_lookup"}]},
        ],
        "decisions": [],
        # Two workers named the same order: the World changes tab lists the record and its committed writes.
        "shared_records": [
            {"key": "order_id=1042", "argument": "order_id", "value": "1042", "committed_writes": 1,
             "truncated": False,
             "actions": [
                 {"who": "worker:order_lookup", "tool": "list_refunds", "outcome": "committed", "write": None},
                 {"who": "worker:refund", "tool": "issue_refund", "outcome": "committed", "write": True},
             ]},
        ],
    }
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        completed_at=timezone.now(),
        call_metadata={"harness_workers": record, "harness_trial_state": trial_state},
    )
    # The span the trace is: in the agent's project, marked with this run and this call, as the harness marks them.
    send_span(project.id, trace_id, environment.id, call.id)
    # The run's attempt with its sandbox removed, and a call the user stopped while the refund hand-off was out.
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(current_attempt_number=1)
    HostedHarnessAttempt.no_workspace_objects.create(
        job=environment, attempt_number=1, token_hash="t" * 64, fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(hours=1), cleanup_verified_at=timezone.now(),
    )
    stopped = {
        **record,
        "workers": [
            {**record["workers"][0], "state": "completed"},
            {**record["workers"][1], "state": "cancelled"},
        ],
        "events": record["events"][:4],
    }
    cancelled = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.CANCELLED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        completed_at=timezone.now(),
        # The guest sealed it as the user's stop, as a Stop during the call does.
        call_metadata={
            "harness_workers": stopped,
            "hosted_harness_receipt": {"status": "errored", "failure": {"code": "user_canceled"}},
        },
    )
    # The refund worker runs as its own process: past its deadline the harness ended it (sealed as stopped_workers).
    past_deadline = {
        **record,
        "workers": [
            record["workers"][0],
            {**record["workers"][1], "state": "deadline_passed", "stopped_at": 1763200000.0},
        ],
        "events": record["events"][:4],
    }
    stopped_worker = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        completed_at=timezone.now(),
        call_metadata={"harness_workers": past_deadline},
    )
    print(json.dumps({
        "environmentId": str(environment.id),
        "runTestId": str(run_test.id),
        "testExecutionId": str(execution.id),
        "callExecutionId": str(call.id),
        "traceId": trace_id,
        "cancelledCallExecutionId": str(cancelled.id),
        "stoppedWorkerCallExecutionId": str(stopped_worker.id),
    }))


main()
`;

export function seedParticipantsCall(opts: { organizationId: string; workspaceId: string }): ParticipantsSeed {
  return runInlineSeed<ParticipantsSeed>('e2e-participants-', PARTICIPANTS_SEED_SCRIPT, opts);
}

/**
 * Seeds two connected agents read from their code, each with one active version whose agent document is stored through
 * the product's own `store_agent` (`futureagi/simulate/services/agent_setup.py`), the way the kit's reading arrives:
 *
 * - `withSetting`: the code reads its model from a setting. The document's `model.name` is only that setting's default,
 *   and `extension.model_source` names the setting and the line that reads it (as the kit writes it, TH-10714).
 * - `withoutSetting`: a model with no `model_source`, as every reading stored before the kit recorded settings.
 *
 * The setting's name is minted per call, so the page's sentence can only be this seed's. Built through the ORM for the
 * same reason as `seedParticipantsCall`: no reader runs on this stack, so nothing else stores a source agent.
 */
export interface SourceAgentModelsSeed {
  withSetting: { agentId: string; versionId: string; agentName: string };
  withoutSetting: { agentId: string; versionId: string; agentName: string };
  setting: string;
}

const SOURCE_AGENT_MODELS_SEED_SCRIPT = `
import json
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models import AgentDefinition
from simulate.services.agent_setup import store_agent


def source_agent(name, model_name, extension):
    return {
        "schema_version": "1.0", "type": "chat", "kind": "source", "name": name, "provider_ref": None,
        "behaviour": [{"id": "main", "shape": "external", "instructions": "Answers questions.",
                       "tools": [], "transitions": []}],
        "tools": [],
        "model": {"provider": None, "name": model_name, "temperature": None, "max_tokens": None},
        "voice": None, "telephony": [], "supports": [], "direction_answer": None, "gaps": [],
        "instrumentation": "none", "extension": extension, "setup_hash": "sh1:" + "d" * 64,
    }


def connected(organization, workspace, name, document):
    agent = AgentDefinition.objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="e2e AGENT model setting seed",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = agent.create_version(description="", commit_message="first", status="active")
    store_agent(agent_version_id=version.id, agent=document, sdk_version="0.4.0")
    return {"agentId": str(agent.id), "versionId": str(version.id), "agentName": name}


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    setting = f"E2E_{suffix.upper()}_MODEL"
    with_setting = connected(
        organization, workspace, f"e2e-model-setting-{suffix}-a",
        source_agent(f"e2e_model_setting_{suffix}_a", "vertex_ai/gemini-3.7-flash",
                     {"model_source": {"setting": setting, "path": "agent.py", "line": 19}}),
    )
    without_setting = connected(
        organization, workspace, f"e2e-model-setting-{suffix}-b",
        source_agent(f"e2e_model_setting_{suffix}_b", "gpt-4.1", {}),
    )
    print(json.dumps({"withSetting": with_setting, "withoutSetting": without_setting, "setting": setting}))


main()
`;

export function seedSourceAgentModels(opts: { organizationId: string; workspaceId: string }): SourceAgentModelsSeed {
  return runInlineSeed<SourceAgentModelsSeed>('e2e-model-setting-', SOURCE_AGENT_MODELS_SEED_SCRIPT, opts);
}

/**
 * Seeds a connected agent read from its code whose reading found three agents, stored through the product's own
 * `store_agent` (`futureagi/simulate/services/agent_setup.py`) the way the kit's reading arrives: `main` starts the
 * conversation and hands off to `researcher` and `writer`, `researcher` hands back to `main`, and `writer` has no
 * prompt. The agent's name and the two prompts carry a suffix minted per call, so the page can only show this seed's.
 * With `handoffsFound: false` the reading found no hand-offs: every agent's transitions are empty and its gaps are
 * `flow_not_described`, as a reading that could not follow the hand-offs stores them.
 * Built through the ORM for the same reason as `seedSourceAgentModels`: no reader runs on this stack.
 */
export interface MultiAgentReadingSeed {
  agentId: string;
  versionId: string;
  agentName: string;
  mainPrompt: string;
  researcherPrompt: string;
}

const multiAgentReadingSeedScript = (handoffsFound: boolean) => `
import json
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models import AgentDefinition
from simulate.services.agent_setup import store_agent

HANDOFFS_FOUND = ${handoffsFound ? 'True' : 'False'}


def handoffs(*targets):
    return list(targets) if HANDOFFS_FOUND else []


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    name = f"e2e-multi-agent-{suffix}"
    main_prompt = f"Route each question to the right agent {suffix}."
    researcher_prompt = f"Find sources for the question {suffix}."
    document = {
        "schema_version": "1.0", "type": "chat", "kind": "source", "name": f"e2e_multi_agent_{suffix}",
        "provider_ref": None,
        "behaviour": [
            {"id": "main", "shape": "external", "instructions": main_prompt, "tools": [],
             "transitions": handoffs("researcher", "writer")},
            {"id": "researcher", "shape": "external", "instructions": researcher_prompt, "tools": ["web_search"],
             "transitions": handoffs("main")},
            {"id": "writer", "shape": "external", "instructions": None, "tools": ["write_report"],
             "transitions": []},
        ],
        "tools": [
            {"name": "web_search", "description": "Search the web.", "kind": "builtin", "parameters": None,
             "endpoint": None},
            {"name": "write_report", "description": "Write the report.", "kind": "builtin", "parameters": None,
             "endpoint": None},
        ],
        "model": {"provider": None, "name": "gpt-4.1", "temperature": None, "max_tokens": None},
        "voice": None, "telephony": [], "supports": [], "direction_answer": None,
        "gaps": [] if HANDOFFS_FOUND else ["flow_not_described"],
        "instrumentation": "none", "extension": {}, "setup_hash": "sh1:" + "e" * 64,
    }
    agent = AgentDefinition.objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="e2e multi-agent reading seed",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = agent.create_version(description="", commit_message="first", status="active")
    store_agent(agent_version_id=version.id, agent=document, sdk_version="0.4.0")
    print(json.dumps({
        "agentId": str(agent.id),
        "versionId": str(version.id),
        "agentName": name,
        "mainPrompt": main_prompt,
        "researcherPrompt": researcher_prompt,
    }))


main()
`;

export function seedMultiAgentReading(opts: {
  organizationId: string;
  workspaceId: string;
  handoffsFound?: boolean;
}): MultiAgentReadingSeed {
  return runInlineSeed<MultiAgentReadingSeed>('e2e-multi-agent-', multiAgentReadingSeedScript(opts.handoffsFound ?? true), opts);
}

/**
 * Seeds a connected agent whose production version holds two values, one the agent's reading lists as required, for
 * the agent page's Values tab (`simulate/agent-definitions/{id}/versions/{vid}/values/`). The values are saved through
 * the product's own `create_agent_version`, so they are encrypted as the agent page stores them; the version is made
 * production with `make_production`, as a passed check makes it. The required list is set on the version's runtime
 * row as a stored reading sets it: the reader is a model run this flow does not need. Nothing is built or checked.
 * The secret strings are minted test values; callers keep them out of the report.
 */
export interface AgentValuesSeed {
  agentId: string;
  versionId: string;
  agentName: string;
  requiredName: string;
  optionalName: string;
  requiredSecret: string;
  optionalSecret: string;
}

const AGENT_VALUES_SEED_SCRIPT = `
import json
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models import AgentDefinition, HarnessAgentVersionRuntime
from simulate.services.harness_agent_versions import create_agent_version, make_production


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    tag = suffix.upper()
    required_name = f"E2E_REQUIRED_{tag}"
    optional_name = f"E2E_OPTIONAL_{tag}"
    required_secret = f"e2e-required-secret-{suffix}"
    optional_secret = f"e2e-optional-secret-{suffix}"
    agent = AgentDefinition.objects.create(
        agent_name=f"e2e-agent-values-{suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="e2e agent values seed",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = create_agent_version(
        agent,
        parent=None,
        env=None,
        source={"kind": "github", "repository": "e2e/agent", "ref": "main",
                "commit_sha": "e" * 40, "visibility": "public"},
        prompt="You help.",
        agent_payload={"connector": "auto", "config": {}},
        secret_values={required_name: required_secret, optional_name: optional_secret},
        trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
        activate=False,
    )
    outcome = make_production(version)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=version).update(
        required_variable_names=[required_name]
    )
    print(json.dumps({
        "agentId": str(agent.id),
        "versionId": str(version.id),
        "agentName": agent.agent_name,
        "requiredName": required_name,
        "optionalName": optional_name,
        "requiredSecret": required_secret,
        "optionalSecret": optional_secret,
        "production": str(outcome),
    }))


main()
`;

export function seedConnectedAgentValues(opts: { organizationId: string; workspaceId: string }): AgentValuesSeed {
  return runInlineSeed<AgentValuesSeed>('e2e-agent-values-', AGENT_VALUES_SEED_SCRIPT, opts);
}

export interface AgentListSeed {
  /** Created first, so it is the older of the two by `created_at`. */
  olderId: string;
  olderName: string;
  olderVersionId: string;
  newerId: string;
  newerName: string;
  newerVersionId: string;
  /** The per-seed token both names end in; it narrows the Connected agents list to these two rows. */
  token: string;
}

// Two plain text agents (no provider, no runtime row, not owned by an environment, so the version route accepts
// them) with one active version each. Both rows are then dated apart by a queryset update, the older first on
// `created_at` and on `updated_at`, so the order before the flow's own new version is the creation order and does not
// depend on how close together the two inserts landed. Built through the ORM for the reason `seedCallExecutions`
// gives: no hosted-agent infra runs in this harness.
const AGENT_LIST_SEED_SCRIPT = `
import json
import os
from datetime import timedelta
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()

from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models import AgentDefinition, AgentVersion


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    now = timezone.now()

    def make(label, age):
        agent = AgentDefinition.objects.create(
            agent_name=f"e2e-agent-order-{label}-{suffix}",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description=f"e2e agent list order seed {label}",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        version = AgentVersion.objects.create(
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            description=f"e2e seed version {label}",
            commit_message="e2e seed",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
        AgentDefinition.no_workspace_objects.filter(id=agent.id).update(
            created_at=now - age, updated_at=now - age
        )
        return agent, version

    older, older_version = make("older", timedelta(hours=2))
    newer, newer_version = make("newer", timedelta(hours=1))
    print(json.dumps({
        "olderId": str(older.id),
        "olderName": older.agent_name,
        "olderVersionId": str(older_version.id),
        "newerId": str(newer.id),
        "newerName": newer.agent_name,
        "newerVersionId": str(newer_version.id),
        "token": suffix,
    }))


main()
`;

export function seedAgentListOrder(opts: { organizationId: string; workspaceId: string }): AgentListSeed {
  return runInlineSeed<AgentListSeed>('e2e-agent-order-', AGENT_LIST_SEED_SCRIPT, opts);
}

/** Runs one seed script in the backend container for the caller's org and workspace; returns its last JSON line. */
function runInlineSeed<T>(prefix: string, script: string, opts: { organizationId: string; workspaceId: string }): T {
  const container = resolveBackendContainer();
  const suffix = `${Date.now().toString(36)}${randomBytes(2).toString('hex')}`;
  const dir = mkdtempSync(join(tmpdir(), prefix));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, script);
  try {
    return runSeedScript(container, scriptPath, `${prefix}${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_WORKSPACE_ID: opts.workspaceId,
      SEED_SUFFIX: suffix,
    }) as T;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

/**
 * Seeds a hosted Run that is under way, for the Stop journey: one call in progress and one case the harness already
 * skipped (stored cancelled with `harness_outcome_status: skipped` and its skipped receipt, as
 * `_call_lifecycle_status` in `futureagi/simulate/services/hosted_harness_ingestion.py` writes it). The Run's attempt
 * has no sandbox, so the user's Stop runs the product's own cancel path to its end on this stack: the workflow signal
 * finds no workflow and `HostedHarnessGateway.cancel` closes the attempt, the job, the Run and its open call as
 * cancelled. Built through the ORM for the same reason as `seedParticipantsCall`: the sandbox that runs calls is not
 * part of this stack.
 */
export interface StopJourneySeed {
  environmentId: string;
  runJobId: string;
  runTestId: string;
  testExecutionId: string;
  ongoingCallExecutionId: string;
  skippedCallExecutionId: string;
  ongoingScenarioName: string;
  skippedScenarioName: string;
}

const STOP_JOURNEY_SEED_SCRIPT = `
import json
import os
import uuid
from datetime import timedelta
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from simulate.models import (
    AgentDefinition,
    HostedHarnessAttempt,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
)
from simulate.models.test_execution import CallExecution, TestExecution


def job(organization, workspace, run_test, name, **fields):
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_test=run_test,
        name=name,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=2,
        payload={"source": {"kind": "archive"}, "metadata": {"name": name}},
        **fields,
    )


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    agent = AgentDefinition.objects.create(
        agent_name=f"e2e-stop-agent-{suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="e2e SIM stop journey seed",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenarios = {}
    for kind in ("ongoing", "skipped"):
        scenarios[kind] = Scenarios.objects.create(
            name=f"e2e-stop-{kind}-{suffix}",
            description="e2e SIM stop journey scenario",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            organization=organization,
            workspace=workspace,
            agent_definition=agent,
            status=StatusType.COMPLETED.value,
        )
    run_test = RunTest.objects.create(
        name=f"e2e-stop-run-{suffix}", agent_definition=agent, organization=organization, workspace=workspace,
    )
    run_test.scenarios.add(*scenarios.values())
    # A built environment: its run detail shows calls rather than the build overview.
    environment = job(organization, workspace, run_test, f"e2e-stop-env-{suffix}")
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        state=HostedHarnessJob.State.COMPLETED, current_stage="completed",
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent,
        status=TestExecution.ExecutionStatus.RUNNING,
        total_scenarios=2,
        total_calls=2,
    )
    # The Run's own job, running on its first attempt, whose sandbox does not exist on this stack.
    run_job = job(organization, workspace, run_test, f"e2e-stop-env-{suffix}", environment=environment,
                  test_execution=execution)
    HostedHarnessJob.no_workspace_objects.filter(id=run_job.id).update(
        state=HostedHarnessJob.State.RUNNING, current_stage="running", current_attempt_number=1,
    )
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=run_job, attempt_number=1, token_hash=uuid.uuid4().hex, fence_hash=uuid.uuid4().hex,
        expires_at=timezone.now() + timedelta(hours=1), state=HostedHarnessAttempt.State.RUNNING,
    )
    ongoing = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenarios["ongoing"],
        status=CallExecution.CallStatus.ONGOING,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        started_at=timezone.now(),
    )
    skipped = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenarios["skipped"],
        status=CallExecution.CallStatus.CANCELLED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        completed_at=timezone.now(),
        call_metadata={"harness_outcome_status": "skipped"},
    )
    # The harness's receipt for the case it skipped, as it posts one before the user stops the Run.
    registration = HostedHarnessScenario.no_workspace_objects.create(
        job=run_job, scenario_key=f"skipped-{suffix}", scenario=scenarios["skipped"], call_execution=skipped,
    )
    HostedHarnessReceipt.no_workspace_objects.create(
        job=run_job, attempt=attempt, scenario=registration, attempt_number=1, digest="sha256:" + "0" * 64,
        status="skipped", body={"scenario_key": registration.scenario_key, "status": "skipped"},
    )
    print(json.dumps({
        "environmentId": str(environment.id),
        "runJobId": str(run_job.id),
        "runTestId": str(run_test.id),
        "testExecutionId": str(execution.id),
        "ongoingCallExecutionId": str(ongoing.id),
        "skippedCallExecutionId": str(skipped.id),
        "ongoingScenarioName": scenarios["ongoing"].name,
        "skippedScenarioName": scenarios["skipped"].name,
    }))


main()
`;

export function seedStopJourney(opts: { organizationId: string; workspaceId: string }): StopJourneySeed {
  return runInlineSeed<StopJourneySeed>('e2e-stop-', STOP_JOURNEY_SEED_SCRIPT, opts);
}

const STOP_CONFIRMATION_SEED_SCRIPT = `
import json
import os
import uuid
from datetime import timedelta
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from simulate.models import (
    AgentDefinition,
    HostedHarnessAttempt,
    HostedHarnessJob,
    RunTest,
    Scenarios,
)
from simulate.models.test_execution import CallExecution, TestExecution


def job(organization, workspace, run_test, name, payload, **fields):
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_test=run_test,
        name=name,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={**payload, "metadata": {"name": name}},
        **fields,
    )


def running_run(organization, workspace, run_test, agent, environment, scenario, name, payload):
    execution = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent,
        status=TestExecution.ExecutionStatus.RUNNING,
        total_scenarios=1,
        total_calls=1,
    )
    run_job = job(organization, workspace, run_test, name, payload, environment=environment,
                  test_execution=execution)
    HostedHarnessJob.no_workspace_objects.filter(id=run_job.id).update(
        state=HostedHarnessJob.State.RUNNING, current_stage="running", current_attempt_number=1,
    )
    HostedHarnessAttempt.no_workspace_objects.create(
        job=run_job, attempt_number=1, token_hash=uuid.uuid4().hex, fence_hash=uuid.uuid4().hex,
        expires_at=timezone.now() + timedelta(hours=1), state=HostedHarnessAttempt.State.RUNNING,
    )
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.ONGOING,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        started_at=timezone.now(),
    )
    return execution, run_job


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    agent = AgentDefinition.objects.create(
        agent_name=f"e2e-stopc-agent-{suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="e2e SIM stop confirmation seed",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.objects.create(
        name=f"e2e-stopc-scenario-{suffix}",
        description="e2e SIM stop confirmation scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name=f"e2e-stopc-run-{suffix}", agent_definition=agent, organization=organization, workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    environment = job(organization, workspace, run_test, f"e2e-stopc-env-{suffix}", {"source": {"kind": "archive"}})
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        state=HostedHarnessJob.State.COMPLETED, current_stage="completed",
    )
    remote, remote_job = running_run(
        organization, workspace, run_test, agent, environment, scenario, f"e2e-stopc-env-{suffix}",
        {"source": {"kind": "remote"}, "agent": {"connector": "http", "config": {}}},
    )
    sandboxed, sandboxed_job = running_run(
        organization, workspace, run_test, agent, environment, scenario, f"e2e-stopc-env-{suffix}",
        {"source": {"kind": "archive"}},
    )
    print(json.dumps({
        "environmentId": str(environment.id),
        "runTestId": str(run_test.id),
        "remoteExecutionId": str(remote.id),
        "remoteJobId": str(remote_job.id),
        "sandboxedExecutionId": str(sandboxed.id),
        "sandboxedJobId": str(sandboxed_job.id),
    }))


main()
`;

export interface StopConfirmationSeed {
  environmentId: string;
  runTestId: string;
  remoteExecutionId: string;
  remoteJobId: string;
  sandboxedExecutionId: string;
  sandboxedJobId: string;
}

export function seedStopConfirmationJourney(opts: { organizationId: string; workspaceId: string }): StopConfirmationSeed {
  return runInlineSeed<StopConfirmationSeed>('e2e-stopc-', STOP_CONFIRMATION_SEED_SCRIPT, opts);
}

const UNFINISHED_RUNS_JOURNEY_SEED_SCRIPT = `
import json
import os
import uuid
from datetime import timedelta
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from simulate.models import (
    AgentDefinition,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
)
from simulate.models.test_execution import CallExecution, TestExecution

BILLABLE_CALL = {
    "started_at": "2026-12-04T09:00:00.000Z",
    "ended_at": "2026-12-04T09:00:15.000Z",
    "duration_ms": 15000,
    "turns": 4,
    "transcript_artifact": None,
    "recording_artifacts": [],
}


def make_job(organization, workspace, run_test, name, **fields):
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_test=run_test,
        name=name,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=2,
        payload={
            "source": {"kind": "archive"},
            "metadata": {
                "name": name,
                "authoring_object_key": "harness/environments/seeded.tar.gz",
            },
        },
        **fields,
    )


def seed_run(
    *,
    organization,
    workspace,
    run_test,
    agent,
    environment,
    env_scenarios,
    scenarios,
    name,
    run_status,
    job_state,
    attempt_state,
    cancel_reason,
    attempt_terminal_reason,
    second_status,
    second_body,
    second_call_status,
):
    now = timezone.now()
    execution = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent,
        status=run_status,
        total_scenarios=2,
        total_calls=2,
        started_at=now - timedelta(minutes=2),
        completed_at=now - timedelta(minutes=1),
        scenario_ids=[str(scenarios["passed"].id), str(scenarios["unfinished"].id)],
    )
    run_job = make_job(
        organization,
        workspace,
        run_test,
        name,
        environment=environment,
        test_execution=execution,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=run_job.id).update(
        state=job_state,
        current_stage=job_state,
        current_attempt_number=1,
        cancel_reason=cancel_reason,
        terminal_at=now - timedelta(minutes=1),
    )
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=run_job,
        attempt_number=1,
        token_hash=uuid.uuid4().hex,
        fence_hash=uuid.uuid4().hex,
        expires_at=now + timedelta(hours=1),
        state=attempt_state,
        terminal_reason=attempt_terminal_reason,
        terminal_event_received=True,
    )
    first_call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenarios["passed"],
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        started_at=now - timedelta(minutes=2),
        completed_at=now - timedelta(minutes=1),
        call_metadata={
            "harness_scenario_key": env_scenarios["passed"].scenario_key,
            "eval_completed": True,
        },
    )
    second_call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenarios["unfinished"],
        status=second_call_status,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        started_at=now - timedelta(minutes=2),
        completed_at=now - timedelta(minutes=1),
        call_metadata={
            "harness_scenario_key": env_scenarios["unfinished"].scenario_key,
            "eval_completed": True,
        },
    )
    first_alloc = HostedHarnessExecution.no_workspace_objects.create(
        job=run_job,
        source_scenario=env_scenarios["passed"],
        execution_key=f"{env_scenarios['passed'].scenario_key}#0",
        trial_index=0,
        call_execution=first_call,
    )
    second_alloc = HostedHarnessExecution.no_workspace_objects.create(
        job=run_job,
        source_scenario=env_scenarios["unfinished"],
        execution_key=f"{env_scenarios['unfinished'].scenario_key}#0",
        trial_index=0,
        call_execution=second_call,
    )
    HostedHarnessReceipt.no_workspace_objects.create(
        job=run_job,
        attempt=attempt,
        scenario=env_scenarios["passed"],
        execution=first_alloc,
        attempt_number=1,
        digest="sha256:" + "1" * 64,
        status="passed",
        body={
            "scenario_key": first_alloc.execution_key,
            "status": "passed",
            "call": BILLABLE_CALL,
            "failure": None,
        },
    )
    HostedHarnessReceipt.no_workspace_objects.create(
        job=run_job,
        attempt=attempt,
        scenario=env_scenarios["unfinished"],
        execution=second_alloc,
        attempt_number=1,
        digest="sha256:" + "2" * 64,
        status=second_status,
        body={"scenario_key": second_alloc.execution_key, **second_body},
    )
    return execution, run_job


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    agent = AgentDefinition.objects.create(
        agent_name=f"e2e-unfinished-agent-{suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="e2e SIM unfinished calls flag seed",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenarios = {}
    for kind in ("passed", "unfinished"):
        scenarios[kind] = Scenarios.objects.create(
            name=f"e2e-unfinished-{kind}-{suffix}",
            description="e2e SIM unfinished calls scenario",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            organization=organization,
            workspace=workspace,
            agent_definition=agent,
            status=StatusType.COMPLETED.value,
        )
    run_test = RunTest.objects.create(
        name=f"e2e-unfinished-run-{suffix}",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(*scenarios.values())
    env_name = f"e2e-unfinished-env-{suffix}"
    environment = make_job(organization, workspace, run_test, env_name)
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        current_stage="completed",
    )
    env_scenarios = {}
    for index, kind in enumerate(("passed", "unfinished"), start=1):
        env_scenarios[kind] = HostedHarnessScenario.no_workspace_objects.create(
            job=environment,
            scenario_key=f"{kind}-{suffix}",
            scenario=scenarios[kind],
            number=index,
            name=scenarios[kind].name,
        )

    # Older run: COMPLETED job with one passed call and one lost result (platform_error, resumable=True: its uncharged call can be resumed).
    completed_exec, completed_job = seed_run(
        organization=organization,
        workspace=workspace,
        run_test=run_test,
        agent=agent,
        environment=environment,
        env_scenarios=env_scenarios,
        scenarios=scenarios,
        name=env_name,
        run_status=TestExecution.ExecutionStatus.COMPLETED,
        job_state=HostedHarnessJob.State.COMPLETED,
        attempt_state=HostedHarnessAttempt.State.COMPLETED,
        cancel_reason=None,
        attempt_terminal_reason=None,
        second_status="errored",
        second_body={
            "status": "errored",
            "call": BILLABLE_CALL,
            "failure": {
                "domain": "platform_sync",
                "stage": "running",
                "code": "result_not_received",
                "message": "result_not_received",
            },
        },
        second_call_status=CallExecution.CallStatus.FAILED,
    )

    # Newer run: CANCELED job (user_canceled) with one passed call and one skipped call (stopped, resumable=True).
    stopped_exec, stopped_job = seed_run(
        organization=organization,
        workspace=workspace,
        run_test=run_test,
        agent=agent,
        environment=environment,
        env_scenarios=env_scenarios,
        scenarios=scenarios,
        name=env_name,
        run_status=TestExecution.ExecutionStatus.CANCELLED,
        job_state=HostedHarnessJob.State.CANCELED,
        attempt_state=HostedHarnessAttempt.State.CANCELED,
        cancel_reason="user_canceled",
        attempt_terminal_reason="user_canceled",
        second_status="skipped",
        second_body={"status": "skipped", "call": None, "failure": None},
        second_call_status=CallExecution.CallStatus.CANCELLED,
    )

    print(json.dumps({
        "environmentId": str(environment.id),
        "runTestId": str(run_test.id),
        "stoppedExecutionId": str(stopped_exec.id),
        "stoppedJobId": str(stopped_job.id),
        "completedExecutionId": str(completed_exec.id),
        "completedJobId": str(completed_job.id),
    }))


main()
`;

export interface UnfinishedRunsJourneySeed {
  environmentId: string;
  runTestId: string;
  stoppedExecutionId: string;
  stoppedJobId: string;
  completedExecutionId: string;
  completedJobId: string;
}

export function seedUnfinishedRunsJourney(opts: {
  organizationId: string;
  workspaceId: string;
}): UnfinishedRunsJourneySeed {
  return runInlineSeed<UnfinishedRunsJourneySeed>(
    'e2e-unfinished-',
    UNFINISHED_RUNS_JOURNEY_SEED_SCRIPT,
    opts,
  );
}

/**
 * Seeds three connected agents in the caller's workspace for the Agent Epochs tab flow
 * (`SIM-E2E-066`, zero `page.route()` stubs):
 * - a GitHub code agent with two completed pickable environments, a finished run on its
 *   main environment (so `launch-options` answers 200), and two Epochs (one Ready for
 *   review with Limited validation and PR #143 in envA, one No safe improvement in envB),
 * - another GitHub code agent with its own environment and Epoch (proving strict scoping),
 * - a hosted Vapi agent with zero Epochs (proving the hosted-agent empty state and
 *   disabled Run Epoch drawer reason).
 */
export interface AgentEpochsJourneySeed {
  codeAgentId: string;
  codeAgentName: string;
  envAId: string;
  envAName: string;
  envBId: string;
  envBName: string;
  epochAId: string;
  epochBId: string;
  otherAgentId: string;
  otherEpochId: string;
  otherEnvName: string;
  hostedAgentId: string;
  hostedAgentName: string;
}

const AGENT_EPOCHS_JOURNEY_SEED_SCRIPT = `
import json
import os
import uuid
from datetime import timedelta
from decimal import Decimal
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from simulate.models import (
    AgentDefinition,
    AgentFixCandidate,
    AgentFixRun,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessEnvironmentVersion,
    HarnessSuiteVersion,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
)
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.pydantic_schemas.agent_fix import FixRequest, Surface
from simulate.services.harness_agent_versions import create_agent_version, make_production


def _make_job(org, ws, run_test, name, payload, **fields):
    return HostedHarnessJob.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        run_test=run_test,
        name=name,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=4,
        payload={**payload, "metadata": {"name": name}},
        **fields,
    )


def _finished_run(org, ws, agent, version, env_job, run_test, suffix, tag):
    env_ver = HarnessEnvironmentVersion.no_workspace_objects.create(
        job=env_job,
        organization=org,
        workspace=ws,
        version_number=1,
        status="active",
        origin="build",
        hash=f"sha256:{uuid.uuid4().hex}{uuid.uuid4().hex}",
        archive_object_key=f"e2e/{suffix}/{tag}-env-v1.tar.gz",
        archive_sha256="a" * 64,
        archive_size=128,
        agent_version=version,
    )
    suite_ver = HarnessSuiteVersion.no_workspace_objects.create(
        job=env_job,
        organization=org,
        workspace=ws,
        version_number=1,
        status="active",
        origin="build",
        hash=f"sha256:{uuid.uuid4().hex}{uuid.uuid4().hex}",
        archive_object_key=f"e2e/{suffix}/{tag}-suite-v1.tar.gz",
        archive_sha256="b" * 64,
        archive_size=128,
        scenario_count=4,
        authored_against=env_ver,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=env_job.id).update(
        environment_version=env_ver,
        suite_version=suite_ver,
    )
    env_job.refresh_from_db()
    execution = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=4,
        total_calls=4,
    )
    run_job = _make_job(
        org,
        ws,
        run_test,
        env_job.name,
        env_job.payload,
        environment=env_job,
        test_execution=execution,
        agent_version=version,
        environment_version=env_ver,
        suite_version=suite_ver,
    )
    now = timezone.now()
    HostedHarnessJob.no_workspace_objects.filter(id=run_job.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        current_stage="completed",
        current_attempt_number=1,
        terminal_at=now - timedelta(minutes=5),
    )
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=run_job,
        attempt_number=1,
        token_hash=uuid.uuid4().hex,
        fence_hash=uuid.uuid4().hex,
        expires_at=now + timedelta(hours=1),
        state=HostedHarnessAttempt.State.COMPLETED,
    )
    keys = []
    for idx, (label, passed) in enumerate(
        [
            ("cancel-fee-waiver", False),
            ("rebook-same-day", False),
            ("split-itinerary", False),
            ("standard-status-check", True),
        ]
    ):
        skey = f"{tag}-{label}-{suffix}"
        keys.append(skey)
        scenario = Scenarios.objects.create(
            name=f"{label} {suffix}",
            description=f"e2e scenario {label}",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            organization=org,
            workspace=ws,
            agent_definition=agent,
            status=StatusType.COMPLETED.value,
        )
        run_test.scenarios.add(scenario)
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            agent_version=version,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            started_at=now - timedelta(minutes=9),
            completed_at=now - timedelta(minutes=6),
            eval_outputs={"goal_met": {"output_bool": passed}},
            call_metadata={
                "harness_scenario_key": skey,
                "harness_trial_index": 0,
                "harness_outcome_status": "passed" if passed else "failed",
                "hosted_harness_receipt": {
                    "scenario_key": skey,
                    "status": "passed" if passed else "failed",
                    "sub_goals": [
                        {"name": "goal_met", "held": passed, "reason": "goal_met"}
                    ],
                },
            },
        )
        env_reg = HostedHarnessScenario.no_workspace_objects.create(
            job=env_job,
            scenario_key=skey,
            scenario=scenario,
            number=idx + 1,
            name=f"{label} {suffix}",
        )
        HostedHarnessExecution.no_workspace_objects.create(
            job=run_job,
            source_scenario=env_reg,
            execution_key=f"{skey}-t0",
            trial_index=0,
            call_execution=call,
        )
        reg = HostedHarnessScenario.no_workspace_objects.create(
            job=run_job,
            scenario_key=skey,
            scenario=scenario,
            call_execution=call,
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=run_job,
            attempt=attempt,
            scenario=reg,
            attempt_number=1,
            digest=f"sha256:{idx:064d}",
            status="completed",
            body={
                "scenario_key": skey,
                "status": "completed",
                "passed": passed,
                "sub_goals": [{"name": "goal_met", "passed": passed}],
            },
        )
    run_job.refresh_from_db()
    return execution, run_job, keys


def _github_agent(org, ws, name, repo, sha_prefix):
    agent = AgentDefinition.objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=False,
        description=f"e2e github agent {name}",
        organization=org,
        workspace=ws,
        languages=["en"],
    )
    version = create_agent_version(
        agent,
        parent=None,
        env=None,
        source={
            "kind": "github",
            "repository": repo,
            "ref": "main",
            "commit_sha": (sha_prefix * 5)[:40],
            "visibility": "public",
        },
        prompt="You help travelers rebook flights accurately.",
        agent_payload={"connector": "auto", "config": {}},
        trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
        activate=False,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=version).update(
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
    )
    make_production(version)
    version.refresh_from_db()
    return agent, version


def main():
    org = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    ws = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    now = timezone.now()

    # 1. Primary GitHub code agent with 2 environments and 2 epochs
    code_agent, code_v1 = _github_agent(
        org, ws, "Order Rebooking Assistant", "acme/rebooking-assistant", "c4f82e1a"
    )
    cand_v2 = create_agent_version(
        code_agent,
        parent=code_v1,
        env=None,
        source={
            "kind": "github",
            "repository": "acme/rebooking-assistant",
            "ref": "main",
            "commit_sha": ("9b3d40e2" * 5)[:40],
            "visibility": "public",
        },
        prompt="You help travelers rebook flights accurately and state fee rules clearly.",
        agent_payload={"connector": "auto", "config": {}},
        trigger=HarnessAgentVersionRuntime.Trigger.FIX,
        activate=False,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=cand_v2).update(
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
    )

    rt_a = RunTest.objects.create(
        name="Flight Rebooking", agent_definition=code_agent, organization=org, workspace=ws
    )
    env_a = _make_job(
        org, ws, rt_a, "Flight Rebooking",
        {"source": {"kind": "github"}, "agent": {"type": "text"}},
        agent_version=code_v1,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=env_a.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        current_stage="completed",
        created_at=now - timedelta(hours=4),
    )
    env_a.refresh_from_db()
    _, run_a, keys_a = _finished_run(org, ws, code_agent, code_v1, env_a, rt_a, suffix, "a")

    rt_b = RunTest.objects.create(
        name="Baggage Claims", agent_definition=code_agent, organization=org, workspace=ws
    )
    env_b = _make_job(
        org, ws, rt_b, "Baggage Claims",
        {"source": {"kind": "github"}, "agent": {"type": "text"}},
        agent_version=code_v1,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=env_b.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        current_stage="completed",
        created_at=now - timedelta(hours=2),
    )
    env_b.refresh_from_db()
    _, run_b, keys_b = _finished_run(org, ws, code_agent, code_v1, env_b, rt_b, suffix, "b")

    req_a = FixRequest(
        target_scenario_keys=keys_a[:3],
        protected_scenario_keys=[keys_a[3]],
        held_back_scenario_keys=keys_a[:2],
        failing_sub_goals=["goal_met"],
        surfaces=[Surface.PROMPT],
        locked_paths=[],
        budget_usd=15.0,
        max_minutes=60,
    ).model_dump(mode="json")
    epoch_a = AgentFixRun.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        environment=env_a,
        source_run=run_a,
        base_agent_version=code_v1,
        state=AgentFixRun.State.READY,
        stage="done",
        step="done",
        plan={
            "target": 3,
            "held_back": 2,
            "must_pass": 1,
            "protected": 1,
            "max_candidates": 4,
            "repeats": 2,
            "baseline_spread_pts": 5,
        },
        request=req_a,
        spent_usd=Decimal("4.2000"),
        started_at=now - timedelta(minutes=50),
        finished_at=now - timedelta(minutes=30),
    )
    AgentFixCandidate.no_workspace_objects.create(
        fix_run=epoch_a,
        attempt=1,
        agent_version=cand_v2,
        patch_object_key=f"e2e/{suffix}/cand-1.patch",
        summary="Clarify same-day change fee waiver",
        outcome=AgentFixCandidate.Outcome.WINNER,
        pull_request_url="https://github.com/acme/rebooking-assistant/pull/143",
        verdict={
            "accepted": True,
            "reason": "Fixed 2 of 2 held-back cases with zero regressions",
            "target_pass_rate": [0.25, 1.0],
            "held_back_pass_rate": [0.0, 1.0],
            "must_pass_regressions": [],
            "must_pass_within_noise": [],
        },
    )

    req_b = FixRequest(
        target_scenario_keys=keys_b[:3],
        protected_scenario_keys=[keys_b[3]],
        held_back_scenario_keys=[],
        failing_sub_goals=["goal_met"],
        surfaces=[Surface.PROMPT],
        locked_paths=[],
        budget_usd=10.0,
        max_minutes=45,
    ).model_dump(mode="json")
    epoch_b = AgentFixRun.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        environment=env_b,
        source_run=run_b,
        base_agent_version=code_v1,
        state=AgentFixRun.State.NO_IMPROVEMENT,
        stage="done",
        step="done",
        request=req_b,
        spent_usd=Decimal("2.8000"),
        started_at=now - timedelta(minutes=25),
        finished_at=now - timedelta(minutes=10),
    )

    # 2. Other code agent in same workspace with its own epoch (must NOT leak into code_agent)
    other_agent, other_v1 = _github_agent(
        org, ws, "Other Billing Bot", "acme/billing-bot", "7a1e55f0"
    )
    rt_o = RunTest.objects.create(
        name="Other Billing Env", agent_definition=other_agent, organization=org, workspace=ws
    )
    env_o = _make_job(
        org, ws, rt_o, "Other Billing Env",
        {"source": {"kind": "github"}, "agent": {"type": "text"}},
        agent_version=other_v1,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=env_o.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        current_stage="completed",
    )
    env_o.refresh_from_db()
    _, run_o, keys_o = _finished_run(org, ws, other_agent, other_v1, env_o, rt_o, suffix, "o")
    epoch_o = AgentFixRun.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        environment=env_o,
        source_run=run_o,
        base_agent_version=other_v1,
        state=AgentFixRun.State.READY,
        stage="done",
        step="done",
        request=FixRequest(
            target_scenario_keys=keys_o[:3],
            protected_scenario_keys=[keys_o[3]],
            failing_sub_goals=["goal_met"],
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=10.0,
            max_minutes=30,
        ).model_dump(mode="json"),
        spent_usd=Decimal("1.5000"),
        started_at=now - timedelta(minutes=15),
        finished_at=now - timedelta(minutes=5),
    )

    # 3. Hosted Vapi agent with zero epochs (proves hosted empty state + disabled Run Epoch)
    hosted_agent = AgentDefinition.objects.create(
        agent_name="Customer Support Line",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+14155550199",
        inbound=True,
        description="Hosted Vapi voice agent for e2e epochs tab test",
        provider="vapi",
        assistant_id=f"asst_{suffix}",
        organization=org,
        workspace=ws,
        languages=["en"],
    )
    AgentVersion.no_workspace_objects.create(
        agent_definition=hosted_agent,
        organization=org,
        workspace=ws,
        version_number=1,
        version_name="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
        commit_message="Initial Vapi sync",
        description="v1",
    )

    print(json.dumps({
        "codeAgentId": str(code_agent.id),
        "codeAgentName": code_agent.agent_name,
        "envAId": str(env_a.id),
        "envAName": env_a.name,
        "envBId": str(env_b.id),
        "envBName": env_b.name,
        "epochAId": str(epoch_a.id),
        "epochBId": str(epoch_b.id),
        "otherAgentId": str(other_agent.id),
        "otherEpochId": str(epoch_o.id),
        "otherEnvName": env_o.name,
        "hostedAgentId": str(hosted_agent.id),
        "hostedAgentName": hosted_agent.agent_name,
    }))


main()
`;

export function seedAgentEpochsJourney(opts: { organizationId: string; workspaceId: string }): AgentEpochsJourneySeed {
  return runInlineSeed<AgentEpochsJourneySeed>('e2e-agent-epochs-', AGENT_EPOCHS_JOURNEY_SEED_SCRIPT, opts);
}

/**
 * Seeds a code (GitHub) agent at active v1, a hosted (Vapi) agent at active v1, and a published
 * workspace library skill with its `production` label on v1, for SIM-E2E-069.
 */
export interface AgentSkillsTabSeed {
  codeAgentId: string;
  codeAgentName: string;
  codeVersionId: string;
  hostedAgentId: string;
  hostedAgentName: string;
  skillId: string;
  skillName: string;
  skillVersionId: string;
}

const AGENT_SKILLS_TAB_SEED_SCRIPT = `
import json
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()

from accounts.models import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from model_hub.services.skills_hub.types import Actor
from model_hub.services.skills_hub.versions import create_skill, publish_files
from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.services.code_archives import store_commit_archive
from simulate.services.harness_agent_versions import create_agent_version, make_production


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    membership = (
        OrganizationMembership.no_workspace_objects.filter(
            organization=organization, is_active=True
        )
        .select_related("user")
        .first()
    )
    user = membership.user if membership else None

    code_agent = AgentDefinition.objects.create(
        agent_name=f"e2e-skills-code-{suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="e2e agent skills tab code agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for member_name, body_bytes in (
            ("source/agent.py", b"def run(prompt: str) -> str:\\n    return prompt\\n"),
            (
                "source/skills/refund-triage/SKILL.md",
                (
                    b"---\\nname: refund-triage\\n"
                    b"description: Triage refund requests before escalating.\\n"
                    b"---\\n\\n# Refund triage\\n\\nCheck order age and eligibility.\\n"
                ),
            ),
        ):
            info = tarfile.TarInfo(name=member_name)
            info.size = len(body_bytes)
            tf.addfile(info, io.BytesIO(body_bytes))
    store_commit_archive(
        organization_id=organization.id,
        workspace_id=workspace.id,
        repository="e2e/skills-agent",
        commit_sha="f" * 40,
        body=buf.getvalue(),
    )

    code_version = create_agent_version(
        code_agent,
        parent=None,
        env=None,
        source={
            "kind": "github",
            "repository": "e2e/skills-agent",
            "ref": "main",
            "commit_sha": "f" * 40,
            "visibility": "public",
        },
        prompt="You help customers.",
        agent_payload={"connector": "auto", "config": {}},
        trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
        activate=False,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=code_version
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    make_production(code_version)

    hosted_agent = AgentDefinition.objects.create(
        agent_name=f"e2e-skills-hosted-{suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="vapi",
        inbound=True,
        description="e2e agent skills tab hosted agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    hosted_version = hosted_agent.create_version(
        description="Hosted voice agent",
        commit_message="Hosted voice agent",
        status=AgentVersion.StatusChoices.ACTIVE,
        organization_id=organization.id,
        workspace=workspace,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=hosted_version,
        agent_definition=hosted_agent,
        organization=organization,
        workspace=workspace,
        source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
        source={"provider": "vapi"},
        agent_payload={},
        hash=("a" * 32) + suffix[:32].ljust(32, "0"),
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
    )

    skill_name = f"e2e-skill-{suffix}"
    actor = Actor(user=user, api_key=None)
    skill = create_skill(
        organization=organization,
        workspace=workspace,
        actor=actor,
        name=skill_name,
        description="Use when handling refund approvals.",
        tags=["support"],
    )
    published = publish_files(
        skill=skill,
        actor=actor,
        files=[
            {
                "path": "SKILL.md",
                "content": (
                    f"---\\nname: {skill_name}\\n"
                    "description: Use when handling refund approvals.\\n"
                    "---\\n\\n# Refund policy\\n\\nVerify order status before approving.\\n"
                ),
            }
        ],
        note="Initial E2E version",
        base_version=None,
        labels=["production"],
        expected_release_revision=0,
        acknowledge_warnings=True,
        source={"type": "api"},
    )

    print(json.dumps({
        "codeAgentId": str(code_agent.id),
        "codeAgentName": code_agent.agent_name,
        "codeVersionId": str(code_version.id),
        "hostedAgentId": str(hosted_agent.id),
        "hostedAgentName": hosted_agent.agent_name,
        "skillId": str(skill.id),
        "skillName": skill.name,
        "skillVersionId": str(published.version.id),
    }))


main()
`;

export function seedAgentSkillsScenario(opts: { organizationId: string; workspaceId: string }): AgentSkillsTabSeed {
  return runInlineSeed<AgentSkillsTabSeed>('e2e-agent-skills-', AGENT_SKILLS_TAB_SEED_SCRIPT, opts);
}

/** Seeded finalized basis runs + stopped-at-limit run on an environment from `seedHarnessEnvironment`. */
export interface RunBudgetsSeed {
  stoppedJobId: string;
  stoppedRunTestId: string;
  stoppedTestExecutionId: string;
}

/**
 * Seeds two finalized 6-call basis runs (15 and 25 credits/call -> 90-150 credit estimate)
 * and one stopped-at-limit run (124 credits final with +4 late-usage adjustment, 2 calls
 * not started due to `usage_exhausted`) on a built Environment. See e2e/lib/run_budgets_seed.py.
 */
export function seedRunBudgetsData(opts: { environmentId: string }): RunBudgetsSeed {
  const suffix = seedSuffix();
  return runSeedScript(
    resolveBackendContainer(),
    fileURLToPath(new URL('./run_budgets_seed.py', import.meta.url)),
    `run-budgets-seed-${suffix}.py`,
    { SEED_ENVIRONMENT_ID: opts.environmentId },
  ) as RunBudgetsSeed;
}

/**
 * Seeds a code agent with a stored source archive in object storage, a built versioned
 * environment with must-pass scenarios, and a finished run with 12 failing + 2 passing
 * scenarios so Constraints tab edits, protected-file picking, Launch narrowing, and
 * real server-side `epoch_wider_than_agent` enforcement run end-to-end with zero stubs.
 */
export interface AgentConstraintsJourneySeed {
  agentId: string;
  agentName: string;
  agentVersionId: string;
  environmentId: string;
  environmentName: string;
  runTestId: string;
  testExecutionId: string;
  failingKeys: string[];
  passingKeys: string[];
  protectedFile: string;
}

const AGENT_CONSTRAINTS_JOURNEY_SEED_SCRIPT = `
import io
import json
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from django.utils import timezone
from minio.error import S3Error

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessSuiteMember,
    HarnessSuiteValidation,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessStageOutput,
    RunTest,
)
from simulate.models.agent_setup import AgentVersionSetup
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.services.harness_versioning import archives
from simulate.services.harness_versioning.versions import record_authoring
from simulate.services.hosted_harness import (
    create_hosted_job,
    create_selected_harness_run,
    pinned_stage_outputs,
    provision_scenarios,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import store_source_archive
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.storage_client import ensure_bucket, get_storage_client

try:
    ensure_bucket(get_storage_client(), UPLOAD_BUCKET_NAME)
except S3Error as exc:
    if exc.code != "BucketAlreadyOwnedByYou":
        raise


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    agent_name = os.environ.get("SEED_AGENT_NAME") or f"e2e-constraints-agent-{suffix}"
    env_name = os.environ.get("SEED_ENV_NAME") or f"e2e-constraints-env-{suffix}"

    source_files = {
        "agent.py": b"PROMPT = 'Be concise and verify policy before refunding.'\\n",
        "prompts/system.md": b"# System Prompt\\nAlways confirm order ID.\\n",
        "src/billing.py": b"def issue_refund(amount):\\n    return amount <= 50\\n",
    }
    stored = store_source_archive(
        organization,
        [io.BytesIO(data) for data in source_files.values()],
        list(source_files),
        f"e2e-constraints-{suffix}",
    )

    agent = AgentDefinition.objects.create(
        agent_name=agent_name,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="e2e SIM-E2E-072 agent constraints seed",
        organization=organization,
        workspace=workspace,
        languages=["en"],
        model="openai/gpt-4o-mini",
    )
    version = AgentVersion.objects.create(
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
        description="v1 archive seed",
        commit_message="Initial archive",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    AgentVersionSetup.all_objects.create(
        agent_version=version,
        status=AgentVersionSetup.Status.STORED,
        agent_kind="source",
        agent_type="chat",
        name=agent.agent_name,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
        hash=f"sha256:{stored['source_fingerprint']}",
        source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
        source={"archive_artifact_id": stored["source_id"]},
        source_fingerprint=stored["source_fingerprint"],
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
    )

    failing_names = [f"refund_case_{i:02d}" for i in range(1, 13)]
    passing_names = ["must_pass_greeting", "must_pass_policy"]
    all_names = failing_names + passing_names
    key_of = lambda n: n.replace("_", "-")
    failing_keys = [key_of(n) for n in failing_names]
    passing_keys = [key_of(n) for n in passing_names]

    refs = {
        name: {
            "key": f"harness-{name.lower()}",
            "manager": "platform-vault",
            "purpose": "target_provider",
            "version": "1",
        }
        for name in ("OPENAI_API_KEY",)
    }
    payload = {
        "schema_version": "futureagi.harness-job.v1",
        "source": {"kind": "archive", "archive_artifact_id": stored["source_id"]},
        "agent": {"connector": "auto", "config": {}, "secret_refs": refs},
        "scenario_count": len(all_names),
        "seed": 42,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 4,
            "memory_mb": 8192,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": 600,
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": ["api.example.com"],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
            "retryable_domains": ["infrastructure"],
        },
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1024,
        },
        "metadata": {"name": env_name},
    }

    environment, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"e2e-constraints-env-{suffix}",
        workspace=workspace,
    )
    run_test = RunTest.objects.create(
        name=f"e2e-constraints-rt-{suffix}",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        name=env_name,
        run_test=run_test,
        agent_version=version,
    )
    environment.refresh_from_db()

    attempt = register_attempt(environment.id, endpoint_base_url="https://e2e-seed.invalid").attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "Suite",
            "modality": "chat",
            "personas": [
                {
                    "scenario_key": key_of(n),
                    "name": n,
                    "role": "customer",
                    "situation": f"Ask about {n}",
                    "outcome": "Resolve accurately",
                    "persona": {"name": n},
                }
                for n in all_names
            ],
        },
    )
    environment.refresh_from_db()
    data = dict(environment.payload)
    data["metadata"] = {
        **(data.get("metadata") or {}),
        "authoring_object_key": (
            f"harness-authoring/{organization.id}/{environment.id}/e2e-constraints-{suffix}.tar.gz"
        ),
    }
    environment.payload = data
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])

    documents = [
        {
            "name": n,
            "scenario_key": key_of(n),
            "instruction": f"Ask about {n}",
            "tests": "t",
            **({"must_pass": True} if key_of(n) in passing_keys else {}),
        }
        for n in all_names
    ]
    authoring_files = {
        "contract.json": json.dumps({"agent": "support", "tools": []}),
        "sub_goals.json": json.dumps(
            {"sub_goals": [{"name": "refund_policy", "what": "checks policy before refunding"}]}
        ),
        "schema.sql": "create table orders(id int);",
        "handlers/lookup.py": "def handle(db):\\n    return {}\\n",
        "scenarios.json": json.dumps(documents),
        "environment-bundle/manifest.json": json.dumps({"files": []}),
        "runtime-validation.json": json.dumps({"status": "passed"}),
    }
    for doc in documents:
        folder = f"scenarios/{doc['name']}"
        authoring_files[f"{folder}/scenario.json"] = json.dumps(doc)
        authoring_files[f"{folder}/ready.py"] = "def ready(world):\\n    return True\\n"
    bundle = archives.pack_archive({p: t.encode() for p, t in authoring_files.items()})
    record_authoring(environment, bundle, origin="authoring")
    environment.refresh_from_db()

    # Mark the 2 passing scenarios as must-pass so Constraints tab shows real must-pass summary.
    for member in HarnessSuiteMember.no_workspace_objects.filter(
        suite_version=environment.suite_version,
        scenario_key__in=passing_keys,
    ):
        member.content = {**(member.content or {}), "must_pass": True}
        member.save(update_fields=["content"])

    # Mark the suite/environment pair as validated so create_selected_harness_run admits immediately.
    HarnessSuiteValidation.no_workspace_objects.update_or_create(
        suite_version=environment.suite_version,
        environment_version=environment.environment_version,
        defaults={
            "status": "passed",
            "proved_at": timezone.now(),
            "proofs": {
                key: {
                    "format": 2,
                    "holds": True,
                    "proved": True,
                    "assumed": [],
                    "blocked_reason": None,
                }
                for key in failing_keys + passing_keys
            },
        },
    )

    pinned = pinned_stage_outputs(environment.environment_version, environment.suite_version)
    for output in [*pinned.values(), {"kind": "environment", "title": "Execution environment", "data": {"a": 1}}]:
        HostedHarnessStageOutput.no_workspace_objects.create(
            job=environment,
            kind=output["kind"],
            title=output["title"],
            summary=output.get("summary") or "",
            data=output["data"],
        )
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        stage_outputs=list(pinned.values()),
        agent_version=version,
    )
    environment.refresh_from_db()

    # Seed a finished source run with 12 failing + 2 passing receipts so Run Epoch opens live.
    source_run, _ = create_selected_harness_run(
        environment,
        scenario_keys=failing_keys + passing_keys,
        trials=1,
        idempotency_key=f"e2e-constraints-run-{suffix}",
    )
    now = timezone.now()
    HostedHarnessJob.no_workspace_objects.filter(id=source_run.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        current_stage="completed",
        terminal_at=now,
        agent_version=version,
    )
    TestExecution.objects.filter(id=source_run.test_execution_id).update(
        status=TestExecution.ExecutionStatus.COMPLETED,
        completed_at=now,
    )
    for execution in HostedHarnessExecution.no_workspace_objects.filter(job=source_run).select_related(
        "source_scenario", "call_execution"
    ):
        key = execution.source_scenario.scenario_key
        passed = key in passing_keys
        call = execution.call_execution
        call.status = CallExecution.CallStatus.COMPLETED
        call.completed_at = now
        call.call_metadata = {
            **(call.call_metadata or {}),
            "hosted_harness_receipt": {
                "scenario_key": key,
                "status": "passed" if passed else "failed",
                "sub_goals": [
                    {
                        "name": "refund_policy",
                        "held": passed,
                        "reason": "followed policy" if passed else "skipped policy check",
                    }
                ],
            },
        }
        call.save(update_fields=["status", "completed_at", "call_metadata"])

    print(
        json.dumps(
            {
                "agentId": str(agent.id),
                "agentName": agent.agent_name,
                "agentVersionId": str(version.id),
                "environmentId": str(environment.id),
                "environmentName": env_name,
                "runTestId": str(source_run.run_test_id),
                "testExecutionId": str(source_run.test_execution_id),
                "failingKeys": failing_keys,
                "passingKeys": passing_keys,
                "protectedFile": "src/billing.py",
            }
        )
    )


main()
`;

export function seedAgentConstraintsJourney(opts: {
  organizationId: string;
  workspaceId: string;
  agentName?: string;
  environmentName?: string;
}): AgentConstraintsJourneySeed {
  const container = resolveBackendContainer();
  const suffix = `${Date.now().toString(36)}${randomBytes(2).toString('hex')}`;
  const dir = mkdtempSync(join(tmpdir(), 'e2e-agent-constraints-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, AGENT_CONSTRAINTS_JOURNEY_SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `seed-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_WORKSPACE_ID: opts.workspaceId,
      SEED_SUFFIX: suffix,
      ...(opts.agentName ? { SEED_AGENT_NAME: opts.agentName } : {}),
      ...(opts.environmentName ? { SEED_ENV_NAME: opts.environmentName } : {}),
    }) as AgentConstraintsJourneySeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

const SANDBOX_CAPACITY_QUEUE_SEED_SCRIPT = `
import json
import os
import uuid
from datetime import timedelta
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from simulate.models import (
    AgentDefinition,
    HostedHarnessJob,
    RunTest,
    SandboxSlot,
    Scenarios,
)
from simulate.models.test_execution import CallExecution, TestExecution


def make_job(organization, workspace, run_test, name, **fields):
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_test=run_test,
        name=name,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={"source": {"kind": "archive"}, "metadata": {"name": name}},
        **fields,
    )


def waiting_run(organization, workspace, run_test, agent, environment, scenario, name, enqueued_at):
    execution = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent,
        status=TestExecution.ExecutionStatus.PENDING,
        total_scenarios=1,
        total_calls=1,
    )
    run_job = make_job(
        organization,
        workspace,
        run_test,
        name,
        environment=environment,
        test_execution=execution,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=run_job.id).update(
        state=HostedHarnessJob.State.WAITING_FOR_CAPACITY,
        current_stage="waiting_for_capacity",
        current_attempt_number=0,
    )
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.REGISTERED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
    )
    slot = SandboxSlot.no_workspace_objects.create(
        organization=organization,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(run_job.id),
        state=SandboxSlot.State.WAITING,
        wait_reason=SandboxSlot.WaitReason.ORG_CAPACITY,
        enqueued_at=enqueued_at,
        wait_heartbeat_at=timezone.now(),
    )
    return execution, run_job, slot


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    now = timezone.now()
    agent = AgentDefinition.objects.create(
        agent_name=f"e2e-capq-agent-{suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="e2e SIM sandbox capacity queue seed",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.objects.create(
        name=f"e2e-capq-scenario-{suffix}",
        description="e2e SIM sandbox capacity queue scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name=f"e2e-capq-run-{suffix}",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    env_name = f"e2e-capq-env-{suffix}"
    environment = make_job(organization, workspace, run_test, env_name)
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        current_stage="completed",
    )
    first_exec, first_job, first_slot = waiting_run(
        organization, workspace, run_test, agent, environment, scenario, env_name,
        now - timedelta(seconds=20),
    )
    second_exec, second_job, second_slot = waiting_run(
        organization, workspace, run_test, agent, environment, scenario, env_name,
        now - timedelta(seconds=10),
    )
    print(json.dumps({
        "environmentId": str(environment.id),
        "envName": env_name,
        "runTestId": str(run_test.id),
        "firstExecutionId": str(first_exec.id),
        "firstJobId": str(first_job.id),
        "firstSlotId": str(first_slot.id),
        "secondExecutionId": str(second_exec.id),
        "secondJobId": str(second_job.id),
        "secondSlotId": str(second_slot.id),
    }))


main()
`;

export interface SandboxCapacityQueueSeed {
  environmentId: string;
  envName: string;
  runTestId: string;
  firstExecutionId: string;
  firstJobId: string;
  firstSlotId: string;
  secondExecutionId: string;
  secondJobId: string;
  secondSlotId: string;
}

export function seedSandboxCapacityQueueJourney(opts: {
  organizationId: string;
  workspaceId: string;
}): SandboxCapacityQueueSeed {
  return runInlineSeed<SandboxCapacityQueueSeed>(
    'e2e-capq-',
    SANDBOX_CAPACITY_QUEUE_SEED_SCRIPT,
    opts,
  );
}
