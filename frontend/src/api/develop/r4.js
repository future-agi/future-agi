// Round 4 hooks (wire shapes in src/_mock/prototype/CONTRACT.md
// "Round 4" and fixtures/world/r4Shapes.js). Frozen API: the hooks and the
// query keys below. Bodies are plain axios calls; every key starts with
// "r4". Polling hooks take `{poll}` (ms; 0/undefined = no polling).
import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import * as generatedApi from "src/generated/api-contracts/api";
const experimentRunRead = (...args) => {
  if (typeof generatedApi.experimentRunRead !== "function") {
    throw new Error("Endpoint experimentRunRead is not available in this backend contract.");
  }
  return generatedApi.experimentRunRead(...args);
};
const experimentRunItemsList = (...args) => {
  if (typeof generatedApi.experimentRunItemsList !== "function") {
    throw new Error("Endpoint experimentRunItemsList is not available in this backend contract.");
  }
  return generatedApi.experimentRunItemsList(...args);
};
import { absentTemplateOf } from "src/launch/absentPathGuard";
import {
  isLaunchBuild,
  launchState,
  showUnreleasedParts,
} from "src/launch/launchSwitch";

// The runner endpoints are served and scoped to the workspace. They are
// offered with the show-unreleased switch on; with it off a launch build needs
// the lead's walked claim. Do not consult the stale generated absent-path
// census for routes now implemented by this surface.
export const runnersConnectAvailable = () =>
  !isLaunchBuild() ||
  showUnreleasedParts() ||
  launchState().madeReal.has("runners.connect");

const E = () => endpoints.develop.r4;
const result = (res) => res?.data?.result ?? res?.data;
const csv = (ids) => (ids ?? []).filter(Boolean).join(",");

// ------------------------------------------------------------------ keys

export const r4Keys = Object.freeze({
  catalog: () => ["r4", "catalog"],
  call: (callId) => ["r4", "call", callId],
  agentDefinitions: (params) => ["r4", "agent-definitions", params ?? {}],
  machines: () => ["r4", "connect", "machines"],
  session: (token) => ["r4", "connect", "session", token],
  activity: (runId) => ["r4", "run", runId, "activity"],
  paths: (runId, compare) => ["r4", "run", runId, "paths", compare ?? null],
  voiceSummary: (datasetId, params) => [
    "r4",
    "voice-summary",
    datasetId,
    params ?? {},
  ],
});

const pollOf = (poll) => (poll && poll > 0 ? poll : false);

// --------------------------------------------------------------- reads

/** GET the run-source catalog (cards, entries, counts, models). */
export function useRunSourceCatalog(opts = {}) {
  const { enabled = true, ...rest } = opts;
  return useQuery({
    queryKey: r4Keys.catalog(),
    queryFn: () => axios.get(E().catalog),
    select: result,
    // No catalog entry while the backend does not serve it: send nothing.
    enabled: Boolean(E()?.catalog) && enabled,
    staleTime: 5 * 60_000,
    ...rest,
  });
}

/** Whether the server can read one call by its id (this release can't). */
export const callReadServed = () => typeof E()?.call === "function";

/** GET one voice call (CallValue); sends nothing where no route serves it. */
export function useCall(callId, opts = {}) {
  const { enabled = true, ...rest } = opts;
  return useQuery({
    queryKey: r4Keys.call(callId),
    queryFn: () => axios.get(E().call(callId)),
    select: result,
    enabled: Boolean(callId) && callReadServed() && enabled,
    staleTime: 60_000,
    ...rest,
  });
}

/** GET Simulate agent definitions (the existing list endpoint). */
export function useAgentDefinitions(params = {}, opts = {}) {
  return useQuery({
    queryKey: r4Keys.agentDefinitions(params),
    queryFn: () => axios.get(endpoints.agentDefinitions.list, { params }),
    select: (res) => res?.data,
    staleTime: 60_000,
    ...opts,
  });
}

/** GET connected machines (C). `{poll}` refreshes heartbeats. */
export function useConnectMachines({ poll, ...opts } = {}) {
  return useQuery({
    queryKey: r4Keys.machines(),
    queryFn: async () => {
      let page = result(await axios.get(E().connectMachines));
      const machines = [...(page?.results ?? [])];
      // Pills can refer to any registered machine, not just the first page.
      // The API bounds each page; never silently label a later machine offline.
      while (page?.has_more) {
        const offset = page.offset + page.limit;
        if (
          !Number.isInteger(offset) ||
          offset <= page.offset ||
          offset > 1_000_000
        )
          throw new Error("Could not read the registered machines.");
        page = result(
          await axios.get(E().connectMachines, {
            params: { limit: 100, offset },
          }),
        );
        machines.push(...(page?.results ?? []));
      }
      return { data: { result: { ...page, results: machines } } };
    },
    select: result,
    refetchInterval: pollOf(poll),
    retry: false,
    ...opts,
  });
}

/** GET a live run's activity (C). `{poll}` while running. */
export function useRunActivity(runId, { poll, offset = 0, ...opts } = {}) {
  const { enabled = true, ...rest } = opts;
  const absent = !runnersConnectAvailable();
  const q = useQuery({
    queryKey: offset
      ? [...r4Keys.activity(runId), { offset }]
      : r4Keys.activity(runId),
    queryFn: () =>
      offset
        ? axios.get(E().runActivity(runId), { params: { limit: 50, offset } })
        : axios.get(E().runActivity(runId)),
    select: result,
    enabled: Boolean(runId) && enabled && !absent,
    refetchInterval: absent ? false : pollOf(poll),
    retry: false,
    ...rest,
  });
  return { ...q, held: Boolean(absent) };
}

/** GET a run's aggregate paths (T); `compare` adds the second run. */
export function useRunPaths(runId, { compare, ...opts } = {}) {
  const { enabled = true, ...rest } = opts;
  // `held`: this build's backend has no paths route (unserved endpoint, launch
  // hold list / absent-path guard, or the 404/501 of an older server), so no
  // invalid request throws and the Paths tab says "Not available in this
  // release". The route's own 404 (`not_found`) is about the run.
  const runPathsEndpoint =
    typeof E()?.runPaths === "function" ? E().runPaths : null;
  const url = runId && runPathsEndpoint ? runPathsEndpoint(runId) : null;
  const absent =
    !runPathsEndpoint ||
    Boolean(url && isLaunchBuild() && absentTemplateOf(url));
  const q = useQuery({
    queryKey: r4Keys.paths(runId, compare),
    queryFn: () =>
      axios.get(runPathsEndpoint(runId), {
        params: compare ? { compare } : undefined,
      }),
    select: result,
    enabled: Boolean(runId) && enabled && !absent,
    // The server reads every trace of the run (up to 15 s): no silent second
    // read on failure, and no new one on each return to the tab. The views
    // say what failed and offer Retry themselves.
    staleTime: 60_000,
    retry: false,
    meta: { errorHandled: true },
    ...rest,
  });
  const errStatus = q.error?.statusCode ?? q.error?.response?.status ?? null;
  const unavailable =
    (errStatus === 404 && q.error?.code !== "not_found") || errStatus === 501;
  return { ...q, held: Boolean(absent || unavailable) };
}

/** GET a dataset's voice summary (X). */
export function useVoiceSummary(
  datasetId,
  { runIds, baselineId, ...opts } = {},
) {
  const params = { runs: csv(runIds), baseline: baselineId ?? undefined };
  const { enabled = true, ...rest } = opts;
  return useQuery({
    queryKey: r4Keys.voiceSummary(datasetId, params),
    queryFn: () => axios.get(E().voiceSummary(datasetId), { params }),
    select: result,
    enabled: Boolean(datasetId) && enabled,
    placeholderData: keepPreviousData,
    // Every reader leaves its voice part out when this read fails.
    meta: { errorHandled: true },
    ...rest,
  });
}

// --------------------------------------------------------------- writes

const post = (url, body) => axios.post(url, body ?? {}).then(result);

/** POST a run control action (stop, resume, watch_on, …). */
export function useRunControl() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ runId, action }) => post(E().runControl(runId), { action }),
    // L2 G3 (one clock): Stop / Resume / confirm act on the run itself, so
    // the header, the grid and the tray refetch with the strip.
    onSuccess: () => qc.invalidateQueries(),
  });
}

/** POST rerun with changes `{params, recipe?, scope, row_ids, trials}`.
 * Prototype only: no server route (RerunWithChangesDialog). */
export function useRerunRun() {
  return useMutation({
    mutationFn: ({ runId, ...body }) => post(E().rerun(runId), body),
  });
}

// Created local runs use the persisted experiment-run contract, not r4 activity
// or the held dataset run catalogue. Reading/retrying never executes a task.
export const persistedRunFinished = (run) =>
  Boolean(
    run?.completed_at ||
      ["completed", "failed", "cancelled"].includes(run?.status),
  );

const persistedResult = (response) => {
  if (response?.data?.status !== true || !response.data.result) {
    throw new Error("Could not read the recorded run. Retry the read.");
  }
  return response.data.result;
};

export function usePersistedRunProgress(
  runId,
  { offset = 0, poll = 2000 } = {},
) {
  return useQuery({
    queryKey: ["experiment-run", runId, "waiting", offset],
    queryFn: async ({ signal }) => {
      const run = persistedResult(await experimentRunRead(runId, { signal }));
      const page = persistedResult(
        await experimentRunItemsList(
          runId,
          { limit: 20, offset, max_value_bytes: 4096 },
          { signal },
        ),
      );
      if (
        run.id !== runId ||
        !run.item_counts ||
        !Number.isInteger(run.plan_size) ||
        page.run_id !== runId ||
        !Array.isArray(page.items) ||
        page.offset !== offset ||
        typeof page.has_more !== "boolean"
      ) {
        throw new Error("Could not read the recorded run. Retry the read.");
      }
      return { run, page };
    },
    enabled: Boolean(runId),
    refetchInterval: (query) =>
      query.state.status === "error" ||
      persistedRunFinished(query.state.data?.run)
        ? false
        : pollOf(poll),
    retry: false,
    refetchOnWindowFocus: false,
    meta: { errorHandled: true },
  });
}
