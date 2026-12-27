import { useCallback, useMemo, useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { getHarnessJob } from "src/api/harness/harness";
import {
  benchmarkReleaseFromApi,
  upstreamUpdateFromApi,
} from "src/api/harness/publicBenchmarks.adapters";
import { getHarnessEnvironment } from "src/api/simulate-environments/harnessEnvironments";
import { harnessDetailToEnvironment } from "src/api/simulate-environments/harnessDetail";
import {
  environmentName,
  terminalStages,
  stages,
  completedStageCount,
} from "src/pages/dashboard/harness/harnessShared";
import { useEnvironmentsStore } from "src/sections/simulate/environments/store/useEnvironmentsStore";
import {
  AWAITING_APPROVAL_STAGE,
  AWAITING_USER_INPUT_STAGE,
  READING_SOURCES_STAGE,
  APPLYING_SOURCES_STAGE,
  SOURCE_READ_FAILED_STAGE,
  SOURCE_NEEDS_REPAIR_STAGE,
  ENV_STATUS,
  PARKED_REFETCH_MS,
} from "src/sections/simulate/environments/myEnvironments.constants";
import {
  VOICE_CONNECTORS,
  buildStatusFor,
  jobStatusFor,
} from "src/sections/simulate/environments/helpers/harnessJobToRow";
import { usePrebuiltEnvironments } from "./prebuilt";
import { keepChat } from "./chatHistory";
import { automaticRunOutcome } from "./automaticRun";
import { conversationInFlight } from "./conversationProjection";
import { environmentVersionsKey, refreshDrafts } from "./versions";
import { useDesignBuild } from "./designBuild";
import { designEnvironmentOf, isDesignEnvId } from "./designEnvironment";
import { useDesignDraftStore } from "src/sections/simulate/environments/design/useDesignDraftStore";
import {
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

// The §6 environment-detail endpoint is implemented on the backend branch but not
// yet merged/served (see environments-api-contracts §6). Until it lands and the
// Swagger surface is regenerated, GET /harness-environments/{id}/ 404s, so the
// detail query stays disabled to keep the live workspace error-free. Flip to true
// once the backend serves §6 — the whole real-detail path (harnessDetailToEnvironment
// merge + real scenarios/evals/amendments/end_conditions/stores) turns on with it.
export const HARNESS_DETAIL_ENABLED = true;

const REFETCH_MS = MIN_FALLBACK_POLL_MS;
const REFETCH_ACTIVE_MS = MIN_FALLBACK_POLL_MS;
const ENVIRONMENT_DETAIL_STALE_TIME_MS = 30_000;

// A READY env is terminal, so without the conversation check a chat reply would
// never poll in. Poll fast while the agent has a turn in flight; otherwise stop
// at a terminal stage; otherwise the steady live tick. `waiting_for_user` is not
// "in flight" — nothing changes server-side until the user answers, and we keep
// the composer enabled while waiting.
// A chat turn's changes are saved after its reply, in the background. Keep the
// steady tick for a short window after a turn ends, so the saved result or a
// refusal (a failed message) shows without waiting for focus or the next send.
// As long as the server holds Save for that publish (PUBLISH_GRACE in drafts.py).
export const SAVE_GRACE_MS = 60000;
const lastBusyAt = new Map();

export const jobRefetchInterval = (data, now = Date.now()) => {
  // Sealing an automatic adaptation and recording its run are separate writes.
  // Keep its Runs tab live through that gap, including after reload.
  const metadata = data?.job?.metadata;
  if (
    metadata?.adaptation?.mode === "run" &&
    (data?.status?.state || data?.status?.stage) === "completed" &&
    !automaticRunOutcome(data)
  )
    return REFETCH_MS;
  const conversationId = data?.conversation?.conversation_id;
  if (conversationInFlight(data?.conversation)) {
    if (conversationId) lastBusyAt.set(conversationId, now);
    return REFETCH_ACTIVE_MS;
  }
  const busyAt = conversationId ? lastBusyAt.get(conversationId) : undefined;
  if (busyAt !== undefined && now - busyAt < SAVE_GRACE_MS) return REFETCH_MS;
  const stage = data?.status?.stage;
  const sourceState = metadata?.source_review?.state;
  const sourcesInFlight =
    sourceState === "reading" ||
    sourceState === "accepting" ||
    stage === READING_SOURCES_STAGE ||
    stage === APPLYING_SOURCES_STAGE;
  if (
    !data?.status?.cancel_requested_at &&
    !sourcesInFlight &&
    (stage === AWAITING_USER_INPUT_STAGE ||
      stage === ENV_STATUS.NEEDS_INPUT ||
      stage === SOURCE_READ_FAILED_STAGE ||
      stage === SOURCE_NEEDS_REPAIR_STAGE ||
      (stage === AWAITING_APPROVAL_STAGE && !data?.job?.metadata?.design))
  )
    return PARKED_REFETCH_MS;
  return terminalStages.has(stage) ? false : REFETCH_MS;
};

// Shared react-query config for the single harness-job poll. The build page's
// progress hook and the workspace both read the same ["harness-job", id] cache
// entry, so there is one network poll that stops itself at a terminal stage.
// The app's axios interceptor rejects a customError carrying the HTTP status at
// `statusCode` (see utils/axios.js) — NOT `response.status`, which is undefined on
// a rejected request. Read `statusCode` first, tolerating a raw axios error too.
const errorStatus = (error) => error?.statusCode ?? error?.response?.status;

// A 404 (job gone / unknown id) is terminal: it must not be retried or polled,
// or a purged/unresolvable id floods the network with a request every 2s and the
// workspace never settles on its "not found" state.
const isJobNotFound = (error) => errorStatus(error) === 404;

// Read the job with only the chat events newer than the ones held, a page at a
// time until caught up.
const readNewer = async (envId, { conversation_id, events: held }) => {
  let after = held.at(-1).sequence;
  let events = [];
  for (;;) {
    const job = await getHarnessJob(envId, { eventsAfter: after });
    // Another conversation, so the cursor was not one of its events.
    if (job.conversation?.conversation_id !== conversation_id) {
      return getHarnessJob(envId);
    }
    const page = job.conversation.events ?? [];
    events = [...events, ...page];
    if (!job.conversation.events_has_newer || !page.length) {
      return { ...job, conversation: { ...job.conversation, events } };
    }
    after = page.at(-1).sequence;
  }
};

// A design's progress comes from its whole chat, but a plain read holds only the
// newest events, so a design's first read takes the rest from the start. A finished
// design shows no progress, so it skips this. If it fails, the newest events show.
const readFirst = async (envId) => {
  const job = await getHarnessJob(envId);
  const { conversation } = job;
  if (
    !designOf(job.job?.metadata) ||
    job.status?.stage === "completed" ||
    !(conversation?.events?.[0]?.sequence > 1)
  )
    return job;
  try {
    return await readNewer(envId, {
      conversation_id: conversation.conversation_id,
      events: [{ sequence: 0 }],
    });
  } catch {
    return job;
  }
};

const readHarnessJob = async (envId, held) => {
  try {
    if (!held?.conversation?.events?.length) return await readFirst(envId);
    return await readNewer(envId, held.conversation);
  } catch (error) {
    // Only the hosted provider reads from a cursor.
    if (errorStatus(error) === 501) return getHarnessJob(envId);
    throw error;
  }
};

const jobStatusSignature = (data) => {
  const status = data?.status || {};
  const conversation = data?.conversation || {};
  const latestEvent = conversation.events?.at(-1)?.sequence ?? "";
  const latestMessage = conversation.messages?.at(-1)?.sequence ?? "";
  const adaptation = data?.job?.metadata?.adaptation_result;
  return [
    status.state || "",
    status.stage || "",
    status.updated_at || "",
    status.cancel_requested_at || "",
    conversation.state || "",
    latestEvent,
    latestMessage,
    data?.job?.metadata?.source_review?.state || "",
    adaptation?.composition_id || "",
    adaptation?.run?.test_execution_id || "",
    Boolean(adaptation?.run_failure),
    Boolean(adaptation?.compose),
  ].join("|");
};

export const harnessJobQuery = (
  envId,
  { enabled = true, queryClient, refetchInterval } = {},
) => ({
  queryKey: ["harness-job", envId],
  queryFn: () =>
    readHarnessJob(envId, queryClient?.getQueryData(["harness-job", envId])),
  structuralSharing: keepChat,
  enabled: Boolean(envId) && enabled,
  retry: (failureCount, error) => !isJobNotFound(error) && failureCount < 3,
  refetchOnWindowFocus: false,
  refetchIntervalInBackground: false,
  refetchInterval:
    refetchInterval ??
    ((query) =>
      isJobNotFound(query.state.error)
        ? false
        : jobRefetchInterval(query.state.data)),
});

/** The job query, updated via WebSocket push with a disconnected fallback poll. */
export const useHarnessJob = (envId, { enabled } = {}) => {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(envId) && (enabled ?? true);
  const { connected, fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    dedupeKey: ["harness-job", envId],
    matches: (event) => {
      if (
        event.resource !== ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB &&
        event.resource !== ENVIRONMENT_UPDATE_RESOURCE.CONVERSATION &&
        event.resource !== ENVIRONMENT_UPDATE_RESOURCE.SOURCE_REVIEW
      ) {
        return false;
      }
      const targetId = String(envId);
      return event.job_id === targetId || event.environment_id === targetId;
    },
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey: ["harness-job", envId] });
    },
  });
  return useQuery(
    harnessJobQuery(envId, {
      enabled,
      queryClient,
      refetchInterval: (query) => {
        if (isJobNotFound(query.state.error)) return false;
        const baseMs = jobRefetchInterval(query.state.data);
        // A waiting build moves up the queue when other jobs leave it, and their
        // updates never name this one, so it is polled with the socket up too.
        if (
          connected &&
          query.state.data?.status?.capacity_queue?.state ===
            "waiting_for_capacity"
        )
          return baseMs;
        return fallbackRefetchInterval(query, {
          active: baseMs !== false,
          baseMs: baseMs || MIN_FALLBACK_POLL_MS,
          signature: jobStatusSignature(query.state.data),
        });
      },
    }),
  );
};

// §6 environment detail. Fetched once on open and refetched by the workspace
// when the job poll crosses `validating_scenarios` (sections appear) or reaches
// a terminal stage (results appear) — the detail endpoint carries no live
// progress of its own (§7), so the ["harness-job", id] poll stays the heartbeat.
export const harnessEnvironmentKey = (envId) => ["harness-environment", envId];

export const harnessEnvironmentQuery = (envId, { enabled = true } = {}) => ({
  queryKey: harnessEnvironmentKey(envId),
  queryFn: () => getHarnessEnvironment(envId),
  enabled: Boolean(envId) && enabled,
  staleTime: ENVIRONMENT_DETAIL_STALE_TIME_MS,
  refetchOnWindowFocus: false,
  retry: (failureCount, error) => !isJobNotFound(error) && failureCount < 3,
});

// A voice transport in the detected connectors wins, same rule as the My
// Environments row mapping.
const agentTypeFor = (connectors = []) =>
  connectors.some((name) => VOICE_CONNECTORS.includes(name)) ? "voice" : "text";

// The real `environment.data.seed` is `manifest.seed` — an arbitrary shape, only
// occasionally the { name, rows, note } tables the sandbox card renders. Return
// tables only when the seed actually carries name-bearing rows, so the caller can
// mock-fill an empty result rather than blank the card.
function seedTablesFromEnvironment(environment = {}) {
  const seed = environment.seed;
  const rows = Array.isArray(seed)
    ? seed
    : Array.isArray(seed?.tables)
      ? seed.tables
      : [];
  return rows
    .map((table) => ({
      name: table?.name,
      rows: table?.rows ?? table?.row_count,
      note: table?.note || "",
    }))
    .filter((table) => table.name);
}

// Parse the run's stage_outputs (kinds contract / environment / scenarios) into
// world fields. Returns null when nothing is
// parseable. Only non-empty fields are set, so a field the run has not produced
// yet stays absent and its panel renders its own empty state — a real
// environment is never filled in from a fixture.
export function stageOutputsToWorld(stageOutputs = []) {
  const outputs = Array.isArray(stageOutputs) ? stageOutputs : [];
  const contract = outputs.find((o) => o?.kind === "contract")?.data || {};
  const environment =
    outputs.find((o) => o?.kind === "environment")?.data || {};
  const scenariosOut = outputs.find((o) => o?.kind === "scenarios")?.data;

  const tools = (contract.tools || [])
    .map((tool) =>
      typeof tool === "string"
        ? { name: tool, args: [], desc: tool }
        : {
            name: tool?.name,
            args: tool?.args || [],
            desc: tool?.description || tool?.name || "",
          },
    )
    .filter((tool) => tool.name);
  const rules = (contract.hard_constraints || []).map(String).filter(Boolean);
  const description = contract.one_liner || null;
  const services = environment.services || [];
  const seedTables = seedTablesFromEnvironment(environment);
  const scenarios = Array.isArray(scenariosOut) ? scenariosOut : [];

  const world = {};
  if (tools.length) world.tools = tools;
  if (rules.length) world.rules = rules;
  if (description) world.description = description;
  if (services.length || seedTables.length) {
    world.seed = { tables: seedTables, services };
  }
  if (scenarios.length) world.scenarios = scenarios;

  return Object.keys(world).length ? world : null;
}

// Raw scenario stage-output rows carry { name, instruction, use_case }; the
// scenario table reads the derived pool shape. Map them so the harness path
// renders the same table the client path does.
const scenarioFromOutput = (row) => ({
  id: row.scenario_key || row.name,
  name: row.name,
  title: row.name,
  task: row.instruction,
  situation: row.instruction,
  useCase: row.use_case || "Generated test case",
  expected: "",
  persona: null,
});

// The initial per-env state for an environment that only exists in the harness
// backend: an endpoint agent, the scenarios the run itself produced, and v1
// versions. Real runs arrive from the executions API.
//
// Scenarios come only from the run's own data: first the scenarios stage output,
// then the job's registered scenarios (serialize_job top-level `scenarios[]`). A
// run that has emitted none bootstraps with none — filling the gap from the
// derived fixture pool put invented scenarios on a real environment.
export function harnessEnvState(item, world) {
  const status = item?.status || {};
  const resolved = world || {};
  const scenarios =
    (resolved.scenarios?.length &&
      resolved.scenarios.map(scenarioFromOutput)) ||
    (Array.isArray(item?.scenarios) && item.scenarios.length
      ? item.scenarios.map(scenarioFromOutput)
      : []);

  const connector = item?.credentials?.detected_connectors?.[0] || "auto";

  return {
    agent: {
      typeId: connector,
      via: "endpoint",
      values: {},
      connectedAt: status.updated_at,
    },
    scenarios,
    scenarioSource: "harness",
    evals: [],
    runs: [],
  };
}

// A design is built by the builder with no agent; once an agent is connected onto it
// (`release_composition`) it is a regular environment.
export const designOf = (metadata) =>
  (!metadata?.release_composition && metadata?.design) || null;

// Map a harness job detail into the environment record the workspace reads. The
// world fields are whatever the run's own stage outputs carry, and nothing else:
// a real environment is never filled in from a fixture, so a field the run has
// not produced stays absent and its panel renders its own empty state.
export function harnessJobToEnvironment(item) {
  const job = item?.job || {};
  const status = item?.status || {};
  const world = stageOutputsToWorld(item?.stage_outputs) ?? {};
  const jobStatus = jobStatusFor(status, job);
  const writtenScenarios = Array.isArray(item?.scenarios)
    ? item.scenarios.length
    : 0;
  const targetScenarios =
    typeof job.scenario_count === "number" && job.scenario_count > 0
      ? job.scenario_count
      : null;
  const scenarioCount =
    jobStatus === ENV_STATUS.BUILDING && targetScenarios != null
      ? targetScenarios
      : writtenScenarios > 0
        ? writtenScenarios
        : targetScenarios;

  const env = {
    id: job.job_id,
    supportsEvidenceImports: !(
      designOf(job.metadata) || job.metadata?.adaptation
    ),
    name: environmentName(job),
    source: job.source || null,
    agentType: agentTypeFor(item?.credentials?.detected_connectors),
    status: jobStatus,
    buildStatus: buildStatusFor(status.stage),
    awaitingApproval:
      jobStatus === ENV_STATUS.AWAITING_APPROVAL && !job.metadata?.design,
    designApproved: job.metadata?.design_review?.status === "approved",
    // The "whose fault" line for a failed build ({domain, stage, code, message},
    // see §7). Null unless the job stage is terminal-failed.
    buildError: status.failure || null,
    buildProgress: {
      done: completedStageCount(status, item?.events),
      total: stages.length,
    },
    platform: {
      runTestId: item?.platform?.run_test_id,
      testExecutionId: item?.platform?.test_execution_id,
    },
    stageOutputs: item?.stage_outputs,
    parallelism: item?.parallelism || null,
    // Whether this environment shows its version history ({enabled, nudges_enabled}).
    // A design has no versions until an agent is connected onto it.
    versioning: designOf(job.metadata)
      ? { ...item?.versioning, enabled: false, untilAgent: true }
      : item?.versioning || null,
    tools: world.tools,
    rules: world.rules,
    seed: world.seed,
    description: world.description,
    evalPreset: world.evalPreset,
    ...(scenarioCount != null ? { counts: { scenarios: scenarioCount } } : {}),
    ...(item?.benchmark_release
      ? { benchmarkRelease: benchmarkReleaseFromApi(item.benchmark_release) }
      : {}),
    ...(item?.upstream_update
      ? { upstreamUpdate: upstreamUpdateFromApi(item.upstream_update) }
      : {}),
  };

  return { env, world };
}

// Versioning flags come from the harness job detail read; while that read is
// still pending and `env.versioning` is not yet populated, the workspace must
// not treat "versioning unknown" as "versioning off".
export const isVersioningPending = (source, env, jobPending) =>
  source === "harness" && env?.versioning == null && Boolean(jobPending);

// Header Run-simulation gating: a built harness job can run through the product
// bridge as soon as it has a run-test id, even before the client canRun is met,
// once its versioning state is known.
export const canRunHeader = (
  source,
  env,
  canRun,
  { versioningPending = false } = {},
) =>
  source === "harness"
    ? !versioningPending &&
      env?.status === ENV_STATUS.READY &&
      Boolean(env?.platform?.runTestId) &&
      canRun
    : canRun;

// Overlay only the keys `extra` actually defines onto `base`, so a real §6 field
// (or a new structured field like amendments) wins while an absent one leaves the
// job-poll value in place rather than blanking it with undefined.
export const overlayDefined = (base, extra) => {
  const merged = { ...base };
  for (const [key, value] of Object.entries(extra)) {
    if (value !== undefined) merged[key] = value;
  }
  return merged;
};

const EARLY_DETAIL_FIELDS = [
  "testSubject",
  "agentPolicy",
  "source",
  "agentMode",
  "connector",
  "containerImage",
  "benchmarkRelease",
  "upstreamUpdate",
];

const withEarlyDetail = (env, detailEnv) => {
  if (!env || !detailEnv || env === detailEnv) return env;
  const early = {};
  EARLY_DETAIL_FIELDS.forEach((key) => {
    if (detailEnv[key] != null) early[key] = detailEnv[key];
  });
  if (env.counts == null && detailEnv.counts != null) {
    early.counts = detailEnv.counts;
  }
  return { ...env, ...early };
};

// A design draft's id opens the environment its approved build makes, read
// from this browser (designEnvironment.js), never fetched. Its scenarios are
// written into the per-env state as the build writes them.
function useDesignEnvironment(envId) {
  const isDesign = isDesignEnvId(envId);
  const draft = useDesignDraftStore((s) => (isDesign ? s.drafts[envId] : null));
  const build = useDesignBuild(isDesign ? envId : null);
  const view = useMemo(
    () => (isDesign ? designEnvironmentOf(draft) : null),
    // The build's polls move the view on.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [isDesign, draft, build],
  );
  const patchEnvState = useEnvironmentsStore((s) => s.patchEnvState);
  const scenarios = view?.envState?.scenarios || null;
  const queryClient = useQueryClient();
  const written = `${draft?.build?.startedAt}:${scenarios?.length ?? "none"}:${build?.status}:${draft?.connectedAgent?.id}`;
  useEffect(() => {
    if (!isDesign || !draft?.build) return;
    patchEnvState(envId, view?.envState || { scenarios: [] });
    // The stubbed reads (drafts, review, versions, scenarios) answer from the
    // draft, so they're asked again as the build moves on.
    queryClient.invalidateQueries({ queryKey: environmentVersionsKey(envId) });
    queryClient.invalidateQueries({ queryKey: ["harness-scenarios", envId] });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isDesign, envId, written]);
  return { isDesign, env: view?.env || null };
}

// Client records and prebuilt templates resolve locally. Other ids go to the
// harness backend; a 404 there means the environment was not found.
export function useEnvironment(envId) {
  const clientEnv = useEnvironmentsStore((s) => s.workspaceEnvs[envId]);
  const prebuilt = usePrebuiltEnvironments();
  const design = useDesignEnvironment(envId);
  const templateEnv = useMemo(
    () => prebuilt.data?.find((tpl) => tpl.id === envId) || null,
    [prebuilt.data, envId],
  );

  // Catalogue entries have no job. Resolve the local catalogue before issuing
  // either backend lookup, including on a cold workspace load.
  const lookupJob =
    !design.isDesign && !clientEnv && !prebuilt.isPending && !templateEnv;
  const jobQuery = useHarnessJob(envId, { enabled: lookupJob });

  // §6 detail (gated by HARNESS_DETAIL_ENABLED). The job poll stays the live
  // heartbeat (§7); the detail carries no progress, so it is fetched once and
  // refetched when the job crosses `validating_scenarios` (sections appear) or a
  // terminal stage (results appear).
  const detailQuery = useQuery(
    harnessEnvironmentQuery(envId, {
      enabled: HARNESS_DETAIL_ENABLED && lookupJob,
    }),
  );
  const stage = jobQuery.data?.status?.stage;
  const detailRefetch = detailQuery.refetch;
  const crossed = useRef({ authored: false, terminal: false });
  useEffect(() => {
    if (!HARNESS_DETAIL_ENABLED || !stage) return;
    const authoredIdx = stages.indexOf("validating_scenarios");
    const idx = stages.indexOf(stage);
    if (
      !crossed.current.authored &&
      idx >= 0 &&
      authoredIdx >= 0 &&
      idx >= authoredIdx
    ) {
      crossed.current.authored = true;
      detailRefetch();
    }
    if (!crossed.current.terminal && terminalStages.has(stage)) {
      crossed.current.terminal = true;
      detailRefetch();
    }
  }, [stage, detailRefetch]);

  // The version history changes when a build, rebuild or extend finishes while
  // this page is open, and when a chat turn saves. Opening an environment that
  // is already finished fetches it once, from the readers themselves. Only the
  // list is refreshed: a saved version's own diff and scenarios never change.
  const queryClient = useQueryClient();
  const refreshVersions = useCallback(
    () =>
      queryClient.invalidateQueries({
        queryKey: environmentVersionsKey(envId),
        exact: true,
      }),
    [queryClient, envId],
  );
  const previousStage = useRef({ envId, stage });
  useEffect(() => {
    const before = previousStage.current;
    previousStage.current = { envId, stage };
    // Switching to another environment is not a stage change of this one.
    if (before.envId !== envId) return;
    if (
      before.stage &&
      !terminalStages.has(before.stage) &&
      terminalStages.has(stage)
    ) {
      refreshVersions();
    }
  }, [envId, stage, refreshVersions]);
  // A turn's save also writes the unsaved changes, under their own key.
  const refreshAfterTurn = useCallback(() => {
    refreshVersions();
    refreshDrafts(queryClient, envId);
  }, [refreshVersions, queryClient, envId]);
  const inFlight = conversationInFlight(jobQuery.data?.conversation);
  const wasInFlight = useRef(inFlight);
  // A turn ended less than SAVE_GRACE_MS ago, so its save may still be landing.
  const [chatSaving, setChatSaving] = useState(false);
  useEffect(() => {
    const ended = wasInFlight.current && !inFlight;
    wasInFlight.current = inFlight;
    if (!ended) return undefined;
    refreshAfterTurn();
    setChatSaving(true);
    // The turn's save lands in the background; read the history again once it has.
    const later = setTimeout(() => {
      refreshAfterTurn();
      setChatSaving(false);
    }, SAVE_GRACE_MS);
    return () => {
      clearTimeout(later);
      setChatSaving(false);
    };
  }, [inFlight, refreshAfterTurn]);

  const detail = useMemo(
    () =>
      detailQuery.data ? harnessDetailToEnvironment(detailQuery.data) : null,
    [detailQuery.data],
  );

  const harness = useMemo(
    () => (jobQuery.data ? harnessJobToEnvironment(jobQuery.data) : null),
    [jobQuery.data],
  );

  if (design.isDesign) {
    return {
      env: design.env,
      source: design.env ? "client" : null,
      bootstrapState: undefined,
      notFound: !design.env,
      isLoading: false,
    };
  }

  if (clientEnv) {
    return {
      env: clientEnv,
      source: "client",
      bootstrapState: undefined,
      notFound: false,
      isLoading: false,
    };
  }

  if (harness || (HARNESS_DETAIL_ENABLED && detail)) {
    // Prefer the real §6 detail once authoring is done: overlay its defined
    // fields onto the job-poll env (which keeps buildProgress + whatever the
    // run's own stage outputs carried for anything §6 has not authored). While
    // still building, or when the detail endpoint is unavailable, this is exactly
    // the previous job-poll path.
    const detailReady = Boolean(detail?.env?.detailReady);
    const base = harness?.env ?? {};
    const merged = detailReady
      ? overlayDefined(base, detail.env)
      : withEarlyDetail(harness?.env ?? detail?.env, detail?.env);
    const env = {
      ...merged,
      ...(base.status ? { status: base.status } : {}),
      ...(base.buildStatus ? { buildStatus: base.buildStatus } : {}),
    };

    // Gate the bootstrap on the detail settling so a slightly-later §6 success is
    // not lost to useEnvState's write-once seed: use the real detail state when
    // ready; else fall back to the job-derived state only once the detail query
    // has resolved (success or error). While the detail is still in flight on a
    // finished env, hold the bootstrap (undefined) for the brief window.
    const detailSettled = !HARNESS_DETAIL_ENABLED || !detailQuery.isPending;
    let bootstrapState;
    if (detailReady) {
      bootstrapState = detail.envState;
    } else if (harness) {
      bootstrapState = detailSettled
        ? harnessEnvState(jobQuery.data, harness.world)
        : undefined;
    }

    return {
      env,
      source: "harness",
      bootstrapState,
      detailReady,
      chatSaving,
      notFound: false,
      isLoading: false,
    };
  }

  if (templateEnv) {
    return {
      env: templateEnv,
      source: "template",
      bootstrapState: undefined,
      notFound: false,
      isLoading: false,
    };
  }

  const notFound =
    isJobNotFound(jobQuery.error) && prebuilt.isSuccess && !templateEnv;

  return {
    env: null,
    source: null,
    bootstrapState: undefined,
    notFound,
    // A non-404 failure to resolve the id (the job fetch errored and no client or
    // template record covers it). Surfaced so the workspace renders a recoverable
    // error state instead of an endless blank placeholder.
    error: notFound ? null : jobQuery.error || null,
    refetch: jobQuery.refetch,
    isLoading: jobQuery.isPending || prebuilt.isPending,
  };
}
