import { useRef } from "react";
import {
  queryOptions,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { apiPath, isContractedApiPath } from "src/api/contracts/api-surface";
import { listHarnessEnvironments } from "src/api/simulate-environments/harnessEnvironments";
import {
  HARNESS_ENVIRONMENTS_KEY,
  harnessEnvironmentKey,
} from "src/api/simulate-environments/environment";
import {
  listRefetchInterval,
  myEnvironmentsListKey,
} from "src/api/simulate-environments/environments";
import { ACTIVE_EXECUTION_STATUSES } from "src/api/simulate-environments/runLifecycle";
import {
  ENVIRONMENT_VERSIONS_KEY,
  environmentVersionsKey,
} from "src/api/simulate-environments/versions";
import {
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";
import { agentKeys } from "./agentKeys";
import { refreshAgentLinks } from "./agentLinks";
import { envStatusFor } from "src/api/simulate-environments/harnessJobToRow";

// Agent detail page data (agent pages contract, sections 2-6).

const unwrap = (data) => data?.result ?? data;

export const agentDetailQueryKey = agentKeys.detail;

/** @typedef {string | null | undefined} AgentId */

/**
 * The agent's detail as the server sends it. The contract types `versions` and
 * `active_version` as plain text and leaves `model_details` open; the must-pass
 * summary always comes whole.
 *
 * @typedef {Omit<import("src/generated/api-contracts/api.schemas").AgentDefinitionDetailResponseApi, "versions" | "active_version" | "model_details" | "must_pass_summary"> & {
 *   versions?: import("src/api/agent-definition/agent-definition-version").ServedAgentVersion<import("src/generated/api-contracts/api.schemas").AgentVersionListResponseApi>[],
 *   active_version?: { id?: string, version_number?: number } | null,
 *   model_details?: { model?: string } | null,
 *   must_pass_summary?: {
 *     total: number,
 *     environments: { id: string, name: string, count: number }[],
 *   } | null,
 * }} AgentDetailBody
 */

/** @param {{ id: string, version_number: number } | null | undefined} v */
const toVersionRef = (v) => (v ? { id: v.id, number: v.version_number } : null);

/** @param {import("src/generated/api-contracts/api.schemas").HarnessRunSummaryApi} raw */
export const toRun = (raw) => ({
  kind: raw.kind,
  testExecutionId: raw.test_execution_id,
  runTestId: raw.run_test_id,
  runTestName: raw.run_test_name ?? "",
  runNumber: raw.run_number,
  status: raw.status,
  environment: raw.environment ?? null,
  agentVersion: toVersionRef(raw.agent_version),
  environmentVersion: toVersionRef(raw.environment_version),
  partial: raw.partial ?? null,
  passed: raw.outcome_passed ?? null,
  failed: raw.outcome_failed ?? null,
  errored: raw.outcome_errored ?? null,
  noScore: raw.outcome_no_score ?? null,
  skipped: raw.outcome_skipped ?? null,
  // The run's pass rate, as its run page, compare and the environment's runs list read it (`graded_pass_rate`: calls
  // passed over calls that passed or failed); null when none did, or when an older server sends no such field.
  passRate: raw.graded_pass_rate ?? null,
  // The calls behind that rate: passed, over its base.
  passPassed: raw.graded_passed,
  passMeasured: raw.graded_measured,
  // The run's trial reliability (errors and trials not started from the seed left out), never shown as its pass rate.
  trialsPassed: raw.trials_passed,
  trialsEvaluated: raw.trials_evaluated,
  trialsInconclusive: raw.trials_inconclusive,
  trialsExcluded: raw.trials_excluded_not_comparable,
  scored: raw.scored,
  startedAt: raw.started_at ?? null,
  completedAt: raw.completed_at ?? null,
});

/** @param {import("src/generated/api-contracts/api.schemas").AgentVersionLibrarySkillApi} raw */
export const toLibrarySkill = (raw) => ({
  id: raw.id,
  skillId: raw.skill_id,
  skillName: raw.skill_name,
  skillDescription: raw.skill_description ?? "",
  selector: raw.selector ?? {},
  selectorKind:
    raw.selector_kind ?? (raw.selector?.label ? "label" : "version"),
  label: raw.label ?? raw.selector?.label ?? null,
  resolvedVersionId: raw.resolved_version_id ?? null,
  resolvedVersionNumber: raw.resolved_version_number ?? null,
  display: raw.display ?? "",
  attachedAt: raw.attached_at ?? null,
});

/** @param {import("src/api/agent-definition/agent-definition-version").ServedAgentVersion<import("src/generated/api-contracts/api.schemas").AgentVersionListResponseApi> | import("src/api/agent-definition/agent-definition-version").ServedAgentVersion<import("src/generated/api-contracts/api.schemas").AgentVersionDetailResponseApi>} v */
export const toVersion = (v) => ({
  id: v.id,
  number: v.version_number,
  label: v.version_name_display || `v${v.version_number}`,
  isActive: !!v.is_active,
  isLatest: !!v.is_latest,
  isDraft: v.status === "draft",
  commitMessage: v.commit_message ?? null,
  createdAt: v.created_at ?? null,
  // From the version's side row; null for a version made before versioning.
  origin: v.origin ?? null,
  check: v.preflight_status ?? null,
  // Where a pending check stands (snapshot, reading, check) and why a failed
  // one failed.
  checkStep: v.check_step ?? null,
  checkStartedAt: v.check_started_at ?? null,
  checkFailure: v.check_failure
    ? {
        code: v.check_failure.code,
        message: v.check_failure.message ?? "",
        retryable: !!v.check_failure.retryable,
        missing: v.check_failure.missing ?? [],
        invalid: v.check_failure.invalid ?? [],
        files: v.check_failure.files ?? [],
        calls: v.check_failure.calls ?? null,
        limit: v.check_failure.limit ?? null,
        providerFailure: v.check_failure.provider_failure ?? null,
      }
    : null,
  environmentsCount: v.environments_count ?? 0,
  noCodeChangesFrom: Number.isInteger(v.no_code_changes_from)
    ? v.no_code_changes_from
    : null,
  canSettleConnector: !!v.can_settle_connector,
  readingEnvironment: v.reading_environment
    ? { id: v.reading_environment.id, name: v.reading_environment.name }
    : null,
  source: v.source ?? null,
  librarySkills: (v.library_skills ?? []).map(toLibrarySkill),
});

export const CHECK_POLL_MS = 5000;

/** @param {{ state?: { data?: { pages?: import("src/api/agent-definition/agent-definition-version").AgentVersionPage[] } } } | undefined} query */
export const pollWhileChecking = (query) =>
  (query?.state?.data?.pages ?? []).some((page) =>
    (page?.results ?? []).some(
      (v) => v.preflight_status === "pending" || v.reading_environment,
    ),
  )
    ? CHECK_POLL_MS
    : false;

/** @returns {"pinned" | "follow"} */
export const toPolicy = (value) => (value === "pinned" ? "pinned" : "follow");

/** @param {import("src/api/agent-definition/agent-definition-version").ServedAgentVersion<import("src/generated/api-contracts/api.schemas").AgentVersionListResponseApi>[] | undefined} versions */
const initialCheckStepOf = (versions) => {
  const mapped = Array.isArray(versions) ? versions.map(toVersion) : [];
  const newest = mapped.find((v) => v.check !== "discarded") ?? null;
  const hasReady = mapped.some(
    (v) => !["pending", "failed", "discarded"].includes(v.check),
  );
  return !hasReady && newest?.check === "pending"
    ? newest.checkStep || "checking"
    : null;
};

/** @param {AgentDetailBody} raw */
export const mapAgentDetail = (raw) => ({
  id: raw.id,
  name: raw.agent_name,
  assistantId: raw.assistant_id || null,
  provider: raw.provider || null,
  apiKey: raw.api_key || null,
  websocketUrl: raw.websocket_url || null,
  livekitUrl: raw.livekit_url || null,
  livekitAgentName: raw.livekit_agent_name || null,
  livekitApiKey: raw.livekit_api_key || null,
  createdAt: raw.created_at ?? null,
  activeVersionId: raw.active_version?.id ?? null,
  activeVersionNumber: raw.active_version?.version_number ?? null,
  versionCount: raw.version_count,
  agentKind: raw.agent_kind ?? null,
  source: raw.source ?? null,
  environmentCount: raw.environment_count,
  // Whether anything still tests it, listed here or not: the server keeps it if so.
  testedByEnvironment: !!raw.tested_by_environment,
  observabilityEnabled: raw.observability_enabled,
  observeProject: raw.observe_project
    ? {
        id: raw.observe_project.id,
        name: raw.observe_project.name,
        hasTraces:
          typeof raw.observe_project.has_traces === "boolean"
            ? raw.observe_project.has_traces
            : null,
      }
    : null,
  agentType: raw.agent_type ?? null,
  description: raw.description || null,
  contactNumber: raw.contact_number || null,
  inbound: typeof raw.inbound === "boolean" ? raw.inbound : null,
  targetSpeaksFirst:
    typeof raw.target_speaks_first === "boolean"
      ? raw.target_speaks_first
      : null,
  languages: raw.languages ?? [],
  model: raw.model || raw.model_details?.model || null,
  connected: !!raw.connected,
  managedBy: raw.managed_by
    ? { id: raw.managed_by.id, name: raw.managed_by.name }
    : null,
  // Whether an environment manages it; the page may not be able to name which.
  managedByEnvironment: !!raw.managed_by_environment,
  // An agent connected on its own is built only once what its first reading
  // found was confirmed.
  foundCheck: {
    required: !!raw.found_check?.required,
    doneAt: raw.found_check?.done_at ?? null,
  },
  initialCheckStep: initialCheckStepOf(raw.versions),
  sourceCheckedAt: raw.source_checked_at ?? null,
  sourceCheckIntervalSeconds: raw.source_check_interval_seconds ?? null,
  observabilityProviderId: raw.observability_provider ?? null,
  epochConstraints: raw.epoch_constraints ?? null,
  mustPassSummary: raw.must_pass_summary ?? null,
  tracingSetup: raw.tracing_setup
    ? {
        entry: raw.tracing_setup.entry ?? null,
        instrumentorPackages: Array.isArray(
          raw.tracing_setup.instrumentor_packages,
        )
          ? raw.tracing_setup.instrumentor_packages.filter(Boolean)
          : [],
        githubWriteAccess:
          typeof raw.tracing_setup.github_write_access === "boolean"
            ? raw.tracing_setup.github_write_access
            : null,
        githubAppConfigured:
          typeof raw.tracing_setup.github_app_configured === "boolean"
            ? raw.tracing_setup.github_app_configured
            : false,
      }
    : null,
});

/** @param {import("src/generated/api-contracts/api.schemas").StoredAgentResponseApi} d */
const toStoredAgent = (d) => ({
  agent: d.agent,
  sdkVersion: d.sdk_version,
  storedAt: d.stored_at,
  setupStale: !!d.setup_stale,
  origin: d.origin ?? "build",
});

/** @param {import("src/api/agent-definition/agent-definition-version").ServedAgentVersion<import("src/generated/api-contracts/api.schemas").AgentVersionDetailResponseApi>} raw */
export const mapVersionDetail = (raw) => ({
  ...toVersion(raw),
  commitMessage: raw.commit_message || null,
  agentKind: raw.agent_kind ?? null,
  apiKey: raw.api_key ?? null,
  source: raw.source ?? null,
  chatTransport: raw.chat_transport ?? null,
  config: raw.configuration_snapshot ?? {},
  // The workers its newest built environment declares, read-only on the Definition tab.
  participants: raw.participants,
});

/**
 * @param {AgentId} agentId
 * @param {{ signal?: AbortSignal }} [options]
 * @returns {Promise<AgentDetailBody>}
 */
export async function fetchAgentDetailRaw(agentId, { signal } = {}) {
  return unwrap(
    (await axios.get(endpoints.agentDefinitions.detail(agentId), { signal }))
      .data,
  );
}

/**
 * `pollCheck` looks again while the agent's first version is still being
 * checked, for a caller that waits for it (`initialCheckStep`).
 *
 * @param {AgentId} agentId
 * @param {{ enabled?: boolean, pollCheck?: boolean }} [options]
 */
export function useAgentDetail(
  agentId,
  { enabled = true, pollCheck = false } = {},
) {
  return useQuery({
    queryKey: agentDetailQueryKey(agentId),
    queryFn: ({ signal }) => fetchAgentDetailRaw(agentId, { signal }),
    select: mapAgentDetail,
    enabled: !!agentId && enabled,
    refetchInterval: pollCheck
      ? (query) =>
          initialCheckStepOf(query.state.data?.versions) ? CHECK_POLL_MS : false
      : false,
  });
}

/**
 * The connection's last recorded import problem (`sync_health` on the
 * observability provider when `status === "error"`), or null when imports are
 * healthy or the field is not served.
 *
 * @param {AgentId} providerId
 * @returns {import("@tanstack/react-query").UseQueryResult<{
 *   status?: string,
 *   reason_code?: string | null,
 *   last_error_code?: string | null,
 *   last_error_at?: string | null,
 *   consecutive_failures?: number,
 *   first_failed_at?: string | null,
 *   last_failed_at?: string | null,
 *   failure_count?: number,
 *   next_retry_at?: string | null,
 * } | null>}
 */
export function useProviderConfigurationHealth(providerId) {
  return useQuery({
    queryKey: ["agents", "provider-health", providerId],
    queryFn: async ({ signal }) =>
      unwrap(
        (
          await axios.get(
            endpoints.agentDefinitions.observabilityProvider(providerId),
            { signal },
          )
        ).data,
      ),
    select: (d) => {
      if (d?.sync_health?.status === "error") {
        return {
          ...d.sync_health,
          reason_code: d.sync_health.last_error_code ?? null,
        };
      }
      if (d?.configuration_health) return d.configuration_health;
      return null;
    },
    enabled: !!providerId,
    // A link to a deleted provider answers 400; the warning is optional, so
    // that is not worth an error toast on the agent page.
    meta: { errorHandled: true },
  });
}

const hasActiveAgentRun = (data) =>
  (data?.results ?? []).some((run) =>
    ACTIVE_EXECUTION_STATUSES.has(run?.status?.toLowerCase()),
  );

const agentRunsStatusSignature = (data) =>
  (data?.results ?? [])
    .map(
      (run) =>
        `${run?.test_execution_id ?? ""}:${run?.status ?? ""}:${run?.outcome_passed ?? ""}:${run?.outcome_failed ?? ""}:${run?.outcome_errored ?? ""}:${run?.outcome_skipped ?? ""}:${run?.graded_passed ?? ""}:${run?.graded_measured ?? ""}:${run?.scored ?? ""}`,
    )
    .join("|");

/**
 * @param {AgentId} agentId
 * @param {{ limit?: number, enabled?: boolean }} [options]
 */
export function useAgentRuns(agentId, { limit = 5, enabled = true } = {}) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(
    agentId && enabled && endpoints.agentDefinitions?.runs,
  );
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    dedupeKey: agentKeys.runs(agentId),
    matches: (event) =>
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN ||
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB,
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey: agentKeys.runs(agentId) });
    },
  });

  return useQuery({
    queryKey: [...agentKeys.runs(agentId), limit],
    queryFn: async ({ signal }) =>
      unwrap(
        (
          await axios.get(endpoints.agentDefinitions.runs(agentId), {
            params: { limit },
            signal,
          })
        ).data,
      ),
    select: (
      /** @type {import("src/generated/api-contracts/api.schemas").AgentRunsResponseApi | undefined} */ d,
    ) => (d?.results ?? []).map(toRun),
    enabled: isEnabled,
    refetchIntervalInBackground: false,
    refetchInterval: (query) =>
      fallbackRefetchInterval(query, {
        active: hasActiveAgentRun(query.state.data),
        baseMs: MIN_FALLBACK_POLL_MS,
        signature: agentRunsStatusSignature(query.state.data),
      }),
  });
}

/**
 * @param {AgentId} agentId
 * @param {AgentId} versionId
 */
const agentVersionQuery = (agentId, versionId) =>
  queryOptions({
    queryKey: agentKeys.version(agentId, versionId),
    queryFn: async ({ signal }) =>
      unwrap(
        (
          await axios.get(
            endpoints.agentDefinitions.versionDetail(agentId, versionId),
            { signal },
          )
        ).data,
      ),
    enabled: !!agentId && !!versionId,
  });

/**
 * The version as the server sends it, for the forms that edit its snapshot.
 *
 * @param {AgentId} agentId
 * @param {AgentId} versionId
 * @returns {import("@tanstack/react-query").UseQueryResult<import("src/api/agent-definition/agent-definition-version").ServedAgentVersion<import("src/generated/api-contracts/api.schemas").AgentVersionDetailResponseApi>>}
 */
export function useAgentVersionDetail(agentId, versionId) {
  return useQuery(agentVersionQuery(agentId, versionId));
}

/**
 * @param {AgentId} agentId
 * @param {AgentId} versionId
 * @param {{ pollCheck?: boolean }} [options]
 * @returns {import("@tanstack/react-query").UseQueryResult<ReturnType<typeof mapVersionDetail>>}
 */
export function useAgentVersion(
  agentId,
  versionId,
  { pollCheck = false } = {},
) {
  return useQuery({
    ...agentVersionQuery(agentId, versionId),
    select: mapVersionDetail,
    refetchInterval: pollCheck
      ? (query) =>
          !query.state.data ||
          query.state.data.preflight_status === "pending" ||
          query.state.data.reading_environment
            ? CHECK_POLL_MS
            : false
      : false,
  });
}

/**
 * The Agent a version stored (GET .../versions/{v}/agent/). The endpoint
 * answers 404 when the version stored none, which reads as null here; any
 * other failure is an error.
 *
 * @param {AgentId} agentId
 * @param {AgentId} versionId
 * @param {{ enabled?: boolean }} [options]
 */
export function useStoredAgent(agentId, versionId, { enabled = true } = {}) {
  return useQuery({
    queryKey: agentKeys.storedAgent(agentId, versionId),
    queryFn: async ({ signal }) => {
      try {
        return unwrap(
          (
            await axios.get(
              endpoints.agentDefinitions.storedAgent(agentId, versionId),
              { signal },
            )
          ).data,
        );
      } catch (e) {
        if (e?.statusCode === 404) return null;
        throw e;
      }
    },
    select: (
      /** @type {import("src/generated/api-contracts/api.schemas").StoredAgentResponseApi | null} */ d,
    ) => (d ? toStoredAgent(d) : null),
    enabled: !!agentId && !!versionId && enabled,
  });
}

/**
 * The names of a version's env values, never a value: each with whether the
 * reading lists it as required and whether the test environment makes it
 * itself, and the required names it has no value for.
 *
 * @param {import("src/generated/api-contracts/api.schemas").AgentVersionValuesResponseApi | null | undefined} d
 */
export const toVersionValues = (d) => ({
  names: (d?.names ?? []).map((one) => ({
    name: one.name,
    required: !!one.required,
    madeByEnvironment: !!one.made_by_environment,
    providerKey: !!one.provider_key,
  })),
  missingRequired: d?.missing_required_names ?? [],
  requiredChoices: Array.isArray(d?.required_choices) ? d.required_choices : [],
  missingRequiredChoices: Array.isArray(d?.missing_required_choices)
    ? d.missing_required_choices
    : [],
  madeByEnvironment: d?.made_by_environment ?? [],
});

/**
 * @param {AgentId} agentId
 * @param {AgentId} versionId
 */
export function useAgentVersionValues(agentId, versionId) {
  return useQuery({
    queryKey: agentKeys.versionValues(agentId, versionId),
    queryFn: async ({ signal }) =>
      unwrap(
        (
          await axios.get(
            endpoints.agentDefinitions.versionValues(agentId, versionId),
            { signal },
          )
        ).data,
      ),
    select: toVersionValues,
    enabled: !!agentId && !!versionId,
  });
}

const ENVIRONMENTS_PAGE = 100;

// Every page, newest first: the tab lists all that the agent's count counts, so a new
// build never pushes an older one off it. A row a new build pushed onto the next page
// is kept once.
const listAgentEnvironments = async (agentId, { signal } = {}) => {
  const rows = new Map();
  for (let page = 1; ; page += 1) {
    const data = await listHarnessEnvironments(
      { agentDefinitionId: agentId, page, limit: ENVIRONMENTS_PAGE },
      { signal },
    );
    const results = data?.results ?? [];
    for (const row of results) if (!rows.has(row.id)) rows.set(row.id, row);
    if (!results.length || page >= (data?.total_pages ?? page)) {
      return { ...data, results: [...rows.values()] };
    }
  }
};

const hasActiveEnvLastRun = (data) =>
  (data?.results ?? []).some((row) =>
    ACTIVE_EXECUTION_STATUSES.has(row?.last_run?.status?.toLowerCase()),
  );

const isRunEvent = (event) =>
  Boolean(event) &&
  (event.resource === ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN ||
    (event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB &&
      event.environment_id !== event.job_id));

const isRunOfListedEnvironment = (event, data) =>
  (data?.results ?? []).some((row) =>
    event.environment_id
      ? row.id === event.environment_id
      : !row.last_run || row.last_run.run_test_id === event.run_test_id,
  );

const isAnotherAgentsEnvironment = (event, agentId, data) =>
  Boolean(event.agent_definition_id) &&
  event.agent_definition_id !== String(agentId) &&
  !(data?.results ?? []).some((row) => row.id === event.environment_id);

const agentEnvironmentsStatusSignature = (data) =>
  (data?.results ?? [])
    .map(
      (row) =>
        `${row?.id ?? ""}:${row?.status ?? ""}:${row?.stage ?? ""}:${row?.agent_version?.id ?? ""}:${row?.agent_policy ?? ""}:${row?.last_run?.test_execution_id ?? ""}:${row?.last_run?.status ?? ""}:${row?.last_run?.graded_pass_rate ?? ""}:${row?.last_run?.outcome_passed ?? ""}:${row?.last_run?.outcome_failed ?? ""}`,
    )
    .join("|");

/**
 * @param {AgentId} agentId
 * @param {{ enabled?: boolean }} [options]
 */
export function useAgentEnvironments(agentId, { enabled = true } = {}) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(agentId && enabled);
  const detailRefreshAgentRef = useRef(null);
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    dedupeKey: agentKeys.environments(agentId),
    matches: (event) => {
      const listed = queryClient.getQueryData(agentKeys.environments(agentId));
      if (isRunEvent(event)) return isRunOfListedEnvironment(event, listed);
      if (isAnotherAgentsEnvironment(event, agentId, listed)) return false;
      const matched =
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB ||
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.VERSIONING ||
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.SOURCE_REVIEW ||
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.BENCHMARK_IMPORT;
      if (matched) detailRefreshAgentRef.current = agentId;
      return matched;
    },
    onInvalidate: (event) => {
      const refreshDetail =
        detailRefreshAgentRef.current === agentId ||
        event?.type !== "environment_update" ||
        !isRunEvent(event.data);
      detailRefreshAgentRef.current = null;
      queryClient.invalidateQueries({
        queryKey: agentKeys.environments(agentId),
      });
      if (refreshDetail) {
        queryClient.invalidateQueries({
          queryKey: agentDetailQueryKey(agentId),
        });
      }
    },
  });

  return useQuery({
    queryKey: agentKeys.environments(agentId),
    queryFn: ({ signal }) => listAgentEnvironments(agentId, { signal }),
    select: (
      /** @type {Partial<import("src/generated/api-contracts/api.schemas").HarnessEnvironmentListResponseApi> | undefined} */ d,
    ) =>
      (d?.results ?? []).map((e) => ({
        id: e.id,
        name: e.name,
        // Mapped like the My Environments table: a built environment is Ready.
        status: envStatusFor(e.stage, e.status),
        // The version this environment tests by default: its own pin, not
        // whatever its last run happened to use.
        agentVersion: toVersionRef(e.agent_version),
        // Whether it follows the agent's production version or is pinned.
        policy: toPolicy(e.agent_policy),
        lastRun: e.last_run ? toRun(e.last_run) : null,
      })),
    enabled: isEnabled,
    refetchIntervalInBackground: false,
    refetchInterval: (query) => {
      const envPollMs = listRefetchInterval(query.state.data);
      const runActive = hasActiveEnvLastRun(query.state.data);
      return fallbackRefetchInterval(query, {
        active: envPollMs !== false || runActive,
        baseMs: runActive
          ? MIN_FALLBACK_POLL_MS
          : envPollMs || MIN_FALLBACK_POLL_MS,
        signature: agentEnvironmentsStatusSignature(query.state.data),
      });
    },
  });
}

/**
 * @param {import("@tanstack/react-query").QueryClient} queryClient
 * @param {AgentId} agentId
 * @param {{ environmentId?: string | null }} [options]
 */
const invalidateVersions = (queryClient, agentId, { environmentId } = {}) =>
  Promise.all([
    queryClient.invalidateQueries({ queryKey: agentDetailQueryKey(agentId) }),
    queryClient.invalidateQueries({ queryKey: agentKeys.versionList(agentId) }),
    queryClient.invalidateQueries({
      queryKey: agentKeys.versionReads(agentId),
    }),
    queryClient.invalidateQueries({
      queryKey: agentKeys.buildPreflights(agentId),
    }),
    queryClient.invalidateQueries({
      queryKey: environmentId
        ? harnessEnvironmentKey(environmentId)
        : HARNESS_ENVIRONMENTS_KEY,
    }),
    queryClient.invalidateQueries({
      queryKey: environmentId
        ? environmentVersionsKey(environmentId)
        : ENVIRONMENT_VERSIONS_KEY,
    }),
    queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() }),
  ]);

/**
 * Invalidate both Agent Tab and Environment Tab caches after starting an
 * environment build from the Agent Detail page.
 *
 * @param {import("@tanstack/react-query").QueryClient} queryClient
 * @param {AgentId} agentId
 */
export const refreshAfterAgentEnvironmentBuild = (queryClient, agentId) =>
  Promise.all([
    queryClient.invalidateQueries({ queryKey: agentDetailQueryKey(agentId) }),
    queryClient.invalidateQueries({
      queryKey: agentKeys.environments(agentId),
    }),
    queryClient.invalidateQueries({ queryKey: agentKeys.connected }),
    queryClient.invalidateQueries({ queryKey: agentKeys.versionList(agentId) }),
    queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() }),
  ]);

/** @param {AgentId} agentId */
export function useDeleteAgent(agentId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: () =>
      axios.delete(endpoints.agentDefinitions.deleteOne(agentId)),
    onSuccess: () => {
      [
        agentDetailQueryKey(agentId),
        agentKeys.versionReads(agentId),
        agentKeys.environments(agentId),
        agentKeys.runs(agentId),
        agentKeys.storedAgents(agentId),
        agentKeys.buildPreflights(agentId),
        agentKeys.versionList(agentId),
      ].forEach((queryKey) => queryClient.removeQueries({ queryKey }));
      queryClient.removeQueries({
        predicate: ({ queryKey }) =>
          queryKey[0] === "agents" &&
          queryKey[1] === "code" &&
          queryKey[3] === agentId,
      });
      return queryClient.invalidateQueries({
        queryKey: agentKeys.connected,
      });
    },
  });
}

/** @param {AgentId} agentId */
export function useEditVoiceCredentials(agentId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (body) =>
      axios.put(endpoints.agentDefinitions.edit(agentId), body),
    onSuccess: () => invalidateVersions(queryClient, agentId),
  });
}

/**
 * Partial update of agent-level Epoch Constraints (never creates a new agent version);
 * null puts back the defaults.
 * @param {AgentId} agentId
 * @returns {import("@tanstack/react-query").UseMutationResult<import("src/generated/api-contracts/api.schemas").AgentDefinitionResponseApi, Error, (Omit<import("src/generated/api-contracts/api.schemas").AgentEpochConstraintsPatchApi, "max_minutes"> & { max_minutes?: number | null }) | null>}
 */
export function useUpdateAgentConstraints(agentId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async (patch) => {
      const payload = unwrap(
        (
          await axios.put(endpoints.agentDefinitions.edit(agentId), {
            epoch_constraints: patch,
          })
        ).data,
      );
      return payload?.agent ?? payload;
    },
    onSuccess: (agent) => {
      if (
        agent &&
        typeof agent === "object" &&
        agent.epoch_constraints !== undefined
      ) {
        queryClient.setQueryData(agentDetailQueryKey(agentId), (prev) =>
          prev
            ? {
                ...prev,
                epoch_constraints: agent.epoch_constraints,
              }
            : prev,
        );
      }
      queryClient.removeQueries({
        queryKey: ["agent-fix-launch-options"],
      });
      return queryClient.invalidateQueries({
        queryKey: agentDetailQueryKey(agentId),
      });
    },
  });
}

/**
 * @param {AgentId} agentId
 * @param {{ onError?: (error: unknown) => void }} [options]
 */
export function useEditAgentConnection(agentId, { onError } = {}) {
  const queryClient = useQueryClient();
  return useMutation({
    gcTime: 0,
    meta: { errorHandled: true },
    onError,
    mutationFn: (
      /** @type {import("src/generated/api-contracts/api.schemas").AgentDefinitionEditRequestApi} */ body,
    ) => axios.put(endpoints.agentDefinitions.edit(agentId), body),
    onSuccess: () =>
      Promise.all([
        invalidateVersions(queryClient, agentId),
        queryClient.invalidateQueries({ queryKey: agentKeys.connected }),
      ]),
  });
}

/**
 * @param {AgentId} agentId
 * @param {{ errorHandled?: boolean }} [options]
 */
export function useSetObservability(agentId, { errorHandled = false } = {}) {
  const queryClient = useQueryClient();
  return useMutation({
    ...(errorHandled ? { meta: { errorHandled: true } } : {}),
    mutationFn: (/** @type {{ enabled: boolean }} */ { enabled }) =>
      axios.put(endpoints.agentDefinitions.edit(agentId), {
        observability_enabled: enabled,
      }),
    onSuccess: () =>
      Promise.all([
        queryClient.invalidateQueries({
          queryKey: agentDetailQueryKey(agentId),
        }),
        queryClient.invalidateQueries({
          queryKey: agentKeys.buildPreflights(agentId),
        }),
        queryClient.invalidateQueries({ queryKey: agentKeys.connected }),
      ]),
  });
}

/**
 * Links an agent to the tracing project its production traces land in, or
 * reserves a new empty project; a null projectId clears the link.
 *
 * @param {AgentId} agentId
 * @param {{ errorHandled?: boolean }} [options]
 */
export function useLinkObserveProject(agentId, { errorHandled = false } = {}) {
  const queryClient = useQueryClient();
  return useMutation({
    ...(errorHandled ? { meta: { errorHandled: true } } : {}),
    mutationFn: (
      /** @type {{ projectId?: string | null, projectName?: string, reserveProject?: boolean, confirmMove?: boolean }} */ input,
    ) => {
      const body = {};
      if (input.reserveProject) {
        body.reserve_project = true;
        if (input.projectName?.trim()) {
          body.production_project_name = input.projectName.trim();
        }
      } else {
        body.production_project_id = input.projectId ?? null;
        if (input.confirmMove) body.confirm_move = true;
      }
      return axios.put(endpoints.agentDefinitions.edit(agentId), body);
    },
    onSuccess: () =>
      Promise.all([
        queryClient.invalidateQueries({
          queryKey: agentDetailQueryKey(agentId),
        }),
        queryClient.invalidateQueries({
          queryKey: agentKeys.buildPreflights(agentId),
        }),
        refreshAgentLinks(queryClient),
        queryClient.invalidateQueries({ queryKey: ["project-list-observe"] }),
      ]),
  });
}

/**
 * Scoped observability & Observe project link for an environment's own agent.
 *
 * @param {string | undefined} environmentId
 * @param {AgentId} agentId
 * @param {{ errorHandled?: boolean }} [options]
 */
export function useEnvironmentObservability(
  environmentId,
  agentId,
  { errorHandled = false } = {},
) {
  const queryClient = useQueryClient();
  return useMutation({
    ...(errorHandled ? { meta: { errorHandled: true } } : {}),
    mutationFn: (
      /** @type {{ enabled?: boolean, projectId?: string | null, projectName?: string, reserveProject?: boolean, confirmMove?: boolean }} */ input,
    ) => {
      const body = {};
      if (typeof input.enabled === "boolean") {
        body.observability_enabled = input.enabled;
      }
      if (input.reserveProject) {
        body.reserve_project = true;
        if (input.projectName?.trim()) {
          body.production_project_name = input.projectName.trim();
        }
      } else if ("projectId" in input) {
        body.production_project_id = input.projectId ?? null;
        if (input.confirmMove) body.confirm_move = true;
      }
      return axios.put(
        apiPath("/simulate/api/harness-environments/{id}/observability/", {
          id: environmentId,
        }),
        body,
      );
    },
    onSuccess: () =>
      Promise.all(
        [
          agentId
            ? queryClient.invalidateQueries({
                queryKey: agentDetailQueryKey(agentId),
              })
            : null,
          agentId
            ? queryClient.invalidateQueries({
                queryKey: agentKeys.buildPreflights(agentId),
              })
            : null,
          refreshAgentLinks(queryClient),
          queryClient.invalidateQueries({ queryKey: ["project-list-observe"] }),
        ].filter(Boolean),
      ),
  });
}

const TRACING_PR_TEMPLATE =
  "/simulate/agent-definitions/{agent_id}/tracing-pr/";

export const isTracingPrAvailable = () =>
  isContractedApiPath(TRACING_PR_TEMPLATE);

/**
 * @param {AgentId} agentId
 * @returns {import("@tanstack/react-query").UseMutationResult<import("src/generated/api-contracts/api.schemas").AgentTracingPullRequestResponseApi, Error, void>}
 */
export function useOpenTracingPr(agentId) {
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async () => {
      if (!isTracingPrAvailable()) {
        throw new Error("Draft pull request setup is not available yet.");
      }
      const url = TRACING_PR_TEMPLATE.replace(
        "{agent_id}",
        encodeURIComponent(String(agentId)),
      );
      return unwrap((await axios.post(url, {})).data);
    },
  });
}

/**
 * The snippets the Observe setup drawer shows: install, keys, telemetry and
 * the instrumentation list, each in Python and TypeScript.
 *
 * @returns {import("@tanstack/react-query").UseQueryResult<Record<string, unknown>>}
 */
export function useObserveSetupCode() {
  return useQuery({
    queryKey: ["observe-setup-code"],
    queryFn: async ({ signal }) =>
      unwrap(
        (
          await axios.get(endpoints.project.getCodeBlockTracer, {
            params: { project_type: "observe" },
            signal,
          })
        ).data,
      ),
    staleTime: Infinity,
  });
}

/**
 * One change to the agent by kind: `sync` reads the branch head, `upload` a
 * new archive, `manual` a prompt edit, `credentials` new values, `skills`
 * attaches or detaches library skills. Answers 202 with the new version, or
 * 200 with `up_to_date` and the version that already stands for that content.
 *
 * @param {AgentId} agentId
 * @returns {import("@tanstack/react-query").UseMutationResult<Omit<import("src/generated/api-contracts/api.schemas").AgentVersionChangeResponseApi, "version"> & { version?: import("src/api/agent-definition/agent-definition-version").ServedAgentVersion<import("src/generated/api-contracts/api.schemas").AgentVersionResponseApi> }, Error, Omit<import("src/generated/api-contracts/api.schemas").AgentVersionChangeRequestApi, "provider"> & { provider?: string }>}
 */
export function useChangeVersion(agentId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async (body) =>
      (
        await axios.post(
          endpoints.agentDefinitions.changeVersion(agentId),
          body,
        )
      ).data,
    // The values sent are not kept once the form is gone.
    gcTime: 0,
    onSuccess: (_data, variables) =>
      Promise.all([
        invalidateVersions(queryClient, agentId),
        queryClient.invalidateQueries({ queryKey: agentKeys.connected }),
        ...(variables?.kind === "skills"
          ? [queryClient.invalidateQueries({ queryKey: ["skills"] })]
          : []),
      ]),
  });
}

/**
 * @param {AgentId} agentId
 * @returns {import("@tanstack/react-query").UseMutationResult<import("src/generated/api-contracts/api.schemas").AgentVersionRestoreResponseApi, Error, { versionId: string }>}
 */
export function useRestoreVersion(agentId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ versionId }) =>
      (
        await axios.post(
          endpoints.agentDefinitions.restoreVersion(agentId, versionId),
          {},
        )
      ).data,
    onSuccess: () =>
      Promise.all([
        invalidateVersions(queryClient, agentId),
        queryClient.invalidateQueries({ queryKey: agentKeys.connected }),
        queryClient.invalidateQueries({ queryKey: ["skills"] }),
      ]),
  });
}

/**
 * Makes a checked version the one in production; environments that follow
 * production move to it, pinned ones are offered it.
 *
 * @param {AgentId} agentId
 * @returns {import("@tanstack/react-query").UseMutationResult<import("src/generated/api-contracts/api.schemas").AgentVersionProductionResponseApi, Error, { versionId: string }>}
 */
export function useSetProduction(agentId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async ({ versionId }) =>
      (
        await axios.post(
          endpoints.agentDefinitions.productionVersion(agentId, versionId),
          {},
        )
      ).data,
    onSuccess: () =>
      Promise.all([
        invalidateVersions(queryClient, agentId),
        queryClient.invalidateQueries({
          queryKey: agentKeys.environments(agentId),
        }),
        queryClient.invalidateQueries({ queryKey: agentKeys.connected }),
      ]),
  });
}

/** @param {AgentId} agentId */
export function useRetryVersion(agentId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (/** @type {{ versionId: string }} */ { versionId }) =>
      axios.post(
        endpoints.agentDefinitions.retryVersion(agentId, versionId),
        {},
      ),
    onSuccess: () =>
      Promise.all([
        invalidateVersions(queryClient, agentId),
        queryClient.invalidateQueries({
          queryKey: ["sandbox-logs", "agent-version", agentId],
        }),
      ]),
  });
}

/** @param {AgentId} agentId */
export function useDiscardVersion(agentId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (/** @type {{ versionId: string }} */ { versionId }) =>
      axios.post(
        endpoints.agentDefinitions.discardVersion(agentId, versionId),
        {},
      ),
    onSuccess: () => invalidateVersions(queryClient, agentId),
  });
}

/**
 * Follow the agent's production version, or pin the environment to one.
 * @param {AgentId} agentId
 */
export function useSetEnvironmentPolicy(agentId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (
      /** @type {{ environmentId: string, policy: "follow" | "pinned", versionId?: string | null }} */
      { environmentId, policy, versionId },
    ) =>
      axios.post(
        endpoints.agentDefinitions.environmentAgentPolicy(environmentId),
        {
          policy,
          ...(versionId ? { version_id: versionId } : {}),
        },
      ),
    onSuccess: (_data, { environmentId }) =>
      Promise.all([
        queryClient.invalidateQueries({
          queryKey: agentKeys.environments(agentId),
        }),
        invalidateVersions(queryClient, agentId, { environmentId }),
      ]),
  });
}

/**
 * What a build from the agent would find: the version, its check, its code.
 *
 * @param {AgentId} agentId
 * @param {AgentId} [versionId]
 * @param {{ enabled?: boolean }} [options]
 * @returns {import("@tanstack/react-query").UseQueryResult<import("src/generated/api-contracts/api.schemas").AgentBuildPreflightResponseApi>}
 */
export function useBuildPreflight(agentId, versionId, { enabled = true } = {}) {
  return useQuery({
    queryKey: agentKeys.buildPreflight(agentId, versionId),
    queryFn: async ({ signal }) =>
      (
        await axios.get(endpoints.agentDefinitions.buildPreflight(agentId), {
          params: versionId ? { version_id: versionId } : {},
          signal,
        })
      ).data,
    enabled: !!agentId && enabled,
    staleTime: 0,
    refetchOnMount: "always",
    // A version still being checked turns ready or failed on its own.
    refetchInterval: (query) =>
      (query?.state?.data?.checks ?? []).some(
        (check) => check.status === "in_progress",
      )
        ? CHECK_POLL_MS
        : false,
  });
}

// The code of a version, read from its stored archive: the tree, one file,
// and what changed against another version (the previous one by default).
// A version with no code answers 404, which reads as null here.
const nullOn404 = async (request) => {
  try {
    return (await request()).data;
  } catch (e) {
    if (e?.statusCode === 404 || e?.response?.status === 404) return null;
    throw e;
  }
};

/**
 * @param {AgentId} agentId
 * @param {AgentId} versionId
 * @param {{ enabled?: boolean, retry?: import("@tanstack/react-query").UseQueryOptions["retry"], errorHandled?: boolean }} [options]
 * @returns {import("@tanstack/react-query").UseQueryResult<import("src/generated/api-contracts/api.schemas").AgentCodeTreeResponseApi | null>}
 */
export function useCodeTree(
  agentId,
  versionId,
  { enabled = true, retry, errorHandled = false } = {},
) {
  return useQuery({
    queryKey: ["agents", "code", "tree", agentId, versionId],
    queryFn: ({ signal }) =>
      nullOn404(() =>
        axios.get(endpoints.agentDefinitions.codeTree(agentId, versionId), {
          signal,
        }),
      ),
    enabled: !!agentId && !!versionId && enabled,
    ...(retry !== undefined ? { retry } : {}),
    ...(errorHandled ? { meta: { errorHandled: true } } : {}),
  });
}

/**
 * @param {AgentId} agentId
 * @param {AgentId} versionId
 * @param {AgentId} path
 * @returns {import("@tanstack/react-query").UseQueryResult<import("src/generated/api-contracts/api.schemas").AgentCodeFileResponseApi | null>}
 */
export function useCodeFile(agentId, versionId, path) {
  return useQuery({
    queryKey: ["agents", "code", "file", agentId, versionId, path],
    queryFn: ({ signal }) =>
      nullOn404(() =>
        axios.get(endpoints.agentDefinitions.codeFile(agentId, versionId), {
          params: { path },
          signal,
        }),
      ),
    enabled: !!agentId && !!versionId && !!path,
  });
}

/**
 * @param {AgentId} agentId
 * @param {AgentId} versionId
 * @param {{ against?: AgentId, enabled?: boolean }} [options]
 * @returns {import("@tanstack/react-query").UseQueryResult<import("src/generated/api-contracts/api.schemas").AgentCodeChangesResponseApi | null>}
 */
export function useCodeChanges(
  agentId,
  versionId,
  { against, enabled = true } = {},
) {
  return useQuery({
    queryKey: [
      "agents",
      "code",
      "changes",
      agentId,
      versionId,
      against ?? null,
    ],
    queryFn: ({ signal }) =>
      nullOn404(() =>
        axios.get(endpoints.agentDefinitions.codeChanges(agentId, versionId), {
          params: against ? { against } : {},
          signal,
        }),
      ),
    enabled: !!agentId && !!versionId && enabled,
  });
}

/**
 * @param {AgentId} agentId
 * @param {AgentId} versionId
 * @param {AgentId} against
 * @returns {import("@tanstack/react-query").UseQueryResult<import("src/generated/api-contracts/api.schemas").AgentCodeCompareResponseApi | null>}
 */
export function useCodeCompare(agentId, versionId, against) {
  return useQuery({
    queryKey: ["agents", "code", "compare", agentId, versionId, against],
    queryFn: ({ signal }) =>
      nullOn404(() =>
        axios.get(endpoints.agentDefinitions.codeCompare(agentId, versionId), {
          params: { against },
          signal,
        }),
      ),
    enabled: !!agentId && !!versionId && !!against,
    staleTime: Infinity,
  });
}

/**
 * @param {AgentId} agentId
 * @param {AgentId} baseVersionId
 * @param {AgentId} targetVersionId
 * @returns {import("@tanstack/react-query").UseQueryResult<import("src/generated/api-contracts/api.schemas").AgentVersionDiffResponseApi>}
 */
export function useVersionDiff(agentId, baseVersionId, targetVersionId) {
  return useQuery({
    queryKey: [
      "agents",
      "version-diff",
      agentId,
      baseVersionId,
      targetVersionId,
    ],
    queryFn: async ({ signal }) => {
      const versionDiffUrl = endpoints.agentDefinitions?.versionDiff;
      if (typeof versionDiffUrl !== "function") {
        throw new Error("Version diff endpoint is unavailable.");
      }
      return unwrap(
        (
          await axios.get(versionDiffUrl(agentId), {
            params: {
              base_version_id: baseVersionId,
              target_version_id: targetVersionId,
            },
            signal,
          })
        ).data,
      );
    },
    enabled: Boolean(
      agentId &&
        baseVersionId &&
        targetVersionId &&
        baseVersionId !== targetVersionId,
    ),
    staleTime: 60_000,
    meta: { errorHandled: true },
  });
}

/**
 * @param {AgentId} agentId
 * @param {AgentId} versionId
 * @param {AgentId} against
 * @param {string[][]} batches
 * @returns {import("@tanstack/react-query").UseQueryResult<import("src/generated/api-contracts/api.schemas").AgentCodePatchesResponseApi>[]}
 */
export function useCodePatches(agentId, versionId, against, batches) {
  return useQueries({
    queries: batches.map((paths) => ({
      queryKey: [
        "agents",
        "code",
        "patches",
        agentId,
        versionId,
        against,
        paths,
      ],
      queryFn: async ({ signal }) =>
        (
          await axios.get(
            endpoints.agentDefinitions.codePatches(agentId, versionId),
            {
              params: { against, path: paths },
              paramsSerializer: { indexes: null },
              signal,
            },
          )
        ).data,
      staleTime: Infinity,
    })),
  });
}
