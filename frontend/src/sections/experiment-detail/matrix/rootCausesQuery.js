// R5 `include=root_causes`: ONE owner per QueryClient and exact key.
//
// Many surfaces read the same root-causes key (the Data tab's Why reader,
// the row drawer, the Matrix grid and its drawer, Paths, Summary, the Iterate
// banner and dock, Task compare). React Query keeps one options object per
// query and the last observer to write it wins, so readers with different
// failure policies used to overwrite each other. Here a single QueryObserver
// per key owns the request, its options and its failure policy. Readers only
// publish a role and whether they need the read; they never write options.
//
// Failure policy, decided when the read fails (retry) and when it settles
// (reporting), from the readers that need the read at that moment:
// - the incomplete-evidence refusal (r5Q) with a Matrix drawer reading →
//   the usual retries and the usual toast;
// - that refusal with a Compare Data or Task compare reader → one attempt
//   per fetch and no toast (the page says it inline);
// - anything else with any reporting reader → the usual retries and toast;
// - only the Matrix grid's background read → the usual retries, no toast.
import {
  useEffect,
  useId,
  useInsertionEffect,
  useMemo,
  useSyncExternalStore,
} from "react";
import {
  CancelledError,
  QueryObserver,
  hashKey,
  isServer,
  useQueryClient,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { analysisKey, analysisParams } from "src/api/develop/analysis";
import { isIncompleteAnalysisEvidence } from "src/api/develop/analysisEvidence";
import { hasLegacyRuns } from "src/utils/legacyRunIds";

export const ROOT_CAUSES_ROLE = Object.freeze({
  /** Reports its failures as usual (Paths, Summary, Iterate, drawers). */
  ORDINARY: "ordinary",
  /** The Matrix grid's own read: never a toast. */
  BACKGROUND: "background",
  /** The Matrix row drawer: the refusal keeps its retry and toast. */
  MATRIX_DRAWER: "matrix-drawer",
  /** Compare runs Data (Why reader and row drawer): refusal shown inline. */
  COMPARE_DATA: "compare-data",
  /** Task compare: refusal shown inline. */
  TASK_COMPARE: "task-compare",
});

/**
 * A role may carry its reader's host (`compare-data#<host>`), so one page
 * can tell its own readers from another page's on the same key. The policy
 * only reads the kind before the `#`.
 */
export const rootCausesRoleKind = (role) => String(role ?? "").split("#")[0];

/** The Compare Data role of one Data host (its Why reader and row drawer). */
export const compareDataRole = (host) =>
  host
    ? `${ROOT_CAUSES_ROLE.COMPARE_DATA}#${host}`
    : ROOT_CAUSES_ROLE.COMPARE_DATA;

const INLINE_ROLES = new Set([
  ROOT_CAUSES_ROLE.COMPARE_DATA,
  ROOT_CAUSES_ROLE.TASK_COMPARE,
]);

export const rootCausesParams = ({ runIds, baselineId }) => ({
  ...analysisParams({ runIds, baselineId }),
  include: "root_causes",
});

export const rootCausesKey = ({ datasetId, runIds, baselineId }) => [
  ...analysisKey(datasetId),
  "root_causes",
  rootCausesParams({ runIds, baselineId }),
];

/**
 * The read can only be sent with a baseline and at least two runs, and
 * never for a Classic (`legacy:`) operand: those have no run records.
 */
export const rootCausesEligible = ({ datasetId, runIds, baselineId }) =>
  Boolean(datasetId && baselineId) &&
  (runIds ?? []).length > 1 &&
  !hasLegacyRuns([...(runIds ?? []), baselineId]);

const projectRootCauses = (res) => ({
  pattern: res?.data?.result?.pattern ?? null,
  causes: res?.data?.result?.root_causes ?? [],
});
const projectOrUndefined = (raw) =>
  raw === undefined ? undefined : projectRootCauses(raw);

/**
 * How a failure of this read is handled, given the readers that need it.
 * Pure; exported for tests.
 * @param {unknown} error
 * @param {{role: string, matches?: (error: unknown) => boolean}[]} roles
 * @returns {"inline"|"quiet"|"report"}
 */
export function rootCausesFailurePolicy(error, roles) {
  const kinds = roles.map((r) => ({ ...r, kind: rootCausesRoleKind(r.role) }));
  if (
    isIncompleteAnalysisEvidence(error) &&
    kinds.some((r) => r.kind === ROOT_CAUSES_ROLE.MATRIX_DRAWER)
  )
    return "report";
  if (
    kinds.some(
      (r) =>
        INLINE_ROLES.has(r.kind) &&
        (r.matches ?? isIncompleteAnalysisEvidence)(error),
    )
  )
    return "inline";
  if (
    !kinds.length ||
    kinds.some((r) => r.kind !== ROOT_CAUSES_ROLE.BACKGROUND)
  )
    return "report";
  return "quiet";
}

class RootCausesOwner {
  constructor(client, { datasetId, queryKey, hash, params }) {
    this.client = client;
    this.hash = hash;
    this.readers = new Map();
    // The roles of the last committed set of readers that needed the read:
    // a read that settles after its last reader left is reported as they
    // asked, never by a default nobody chose.
    this.lastRoles = [];
    this.listeners = new Set();
    this.scheduled = false;
    this.attached = false;
    this.enabled = false;
    this.unsubscribeObserver = null;
    this.detachedState = undefined;
    this.detachedResult = undefined;
    const { retry: fallbackRetry } = client.defaultQueryOptions({ queryKey });
    const fallback = (count, error) => {
      if (typeof fallbackRetry === "function")
        return fallbackRetry(count, error);
      if (typeof fallbackRetry === "boolean") return fallbackRetry;
      return count < (fallbackRetry ?? (isServer ? 0 : 3));
    };
    const owner = this;
    this.base = {
      queryKey,
      queryFn: () =>
        axios.get(endpoints.develop.datasetRuns.analysis(datasetId), {
          params,
        }),
      staleTime: 30_000,
      retry: (count, error) => {
        const roles = owner.liveRoles();
        return (
          roles.length > 0 &&
          rootCausesFailurePolicy(error, roles) !== "inline" &&
          fallback(count, error)
        );
      },
      behavior: {
        onFetch(context) {
          // TanStack does not recheck retry permission after waiting for
          // backoff, focus or reconnect. Gate the actual attempt as well.
          const { fetchFn } = context;
          let attempted = false;
          let lastError;
          context.fetchFn = async () => {
            if (!owner.liveRoles().length) {
              if (attempted) throw lastError;
              // A paused initial read never reached the transport.
              throw new CancelledError({ revert: true });
            }
            attempted = true;
            try {
              return await fetchFn();
            } catch (error) {
              lastError = error;
              throw error;
            }
          };
        },
      },
      meta: {
        get errorHandled() {
          // QueryCache calls the global handler after storing the error.
          const error = client.getQueryState(queryKey)?.error;
          return error != null && owner.policy(error) !== "report";
        },
      },
    };
    this.observer = new QueryObserver(client, { ...this.base, enabled: false });
    this.result = this.observer.getCurrentResult();
  }

  liveRoles() {
    const live = [];
    this.readers.forEach((r) => {
      if (r.enabled) live.push(r);
    });
    return live;
  }

  policy(error) {
    const live = this.liveRoles();
    return rootCausesFailurePolicy(error, live.length ? live : this.lastRoles);
  }

  register(id, reader) {
    this.readers.set(id, reader);
    const owners = ownersOf(this.client);
    if (!owners.has(this.hash)) owners.set(this.hash, this);
    this.schedule();
  }

  unregister(id) {
    if (this.readers.delete(id)) this.schedule();
  }

  detachIfUnused() {
    // Detach after the last reader leaves, without aborting its transport.
    if (!this.readers.size && this.attached) {
      this.attached = false;
      this.enabled = false;
      this.unsubscribeObserver?.();
      this.unsubscribeObserver = null;
    }
  }

  // Readers join, leave and change in effects; StrictMode and one commit
  // can do several back to back. Apply the committed membership once,
  // after the commit: a follower joining or leaving while the read is still
  // needed never touches options or starts a fetch.
  schedule() {
    if (this.scheduled) return;
    this.scheduled = true;
    Promise.resolve().then(this.flush);
  }

  flush = () => {
    this.scheduled = false;
    membershipListenersOf(this.client).forEach((l) => l());
    const needed = [];
    this.readers.forEach((r) => {
      if (r.enabled) needed.push({ role: r.role, matches: r.matches });
    });
    if (needed.length) this.lastRoles = needed;
    const enabled = needed.length > 0;
    if (!this.readers.size) {
      this.detachIfUnused();
      return;
    }
    if (!this.attached) {
      this.enabled = enabled;
      this.observer.setOptions({ ...this.base, enabled });
      this.unsubscribeObserver = this.observer.subscribe(this.onResult);
      this.attached = true;
      this.onResult(this.observer.getCurrentResult());
      return;
    }
    if (enabled !== this.enabled) {
      this.enabled = enabled;
      if (enabled) {
        // The first reader that needs the read is a real mount: apply the
        // client's mount policy (refetchOnMount, retryOnMount) as a newly
        // mounted query would, by re-subscribing with the read enabled. A
        // flight in progress is resumed, never started again.
        this.unsubscribeObserver?.();
        this.observer.setOptions({ ...this.base, enabled });
        this.unsubscribeObserver = this.observer.subscribe(this.onResult);
        this.onResult(this.observer.getCurrentResult());
      } else {
        this.observer.setOptions({ ...this.base, enabled });
      }
    }
  };

  onResult = (result) => {
    if (result === this.result) return;
    this.result = result;
    this.listeners.forEach((l) => l());
  };

  onRemoved() {
    if (!this.readers.size) {
      const owners = ownersOf(this.client);
      if (owners.get(this.hash) === this) owners.delete(this.hash);
      return;
    }
    // Removed while still read (the client was cleared): like a mounted
    // query, nothing is fetched until a reader asks again.
  }

  subscribe = (listener) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  getSnapshot = () => {
    if (this.attached) return this.result;
    // Not read yet (first render) or no longer read: the cache as it is now.
    const state = this.client.getQueryCache().get(this.hash)?.state;
    if (this.detachedResult && state === this.detachedState)
      return this.detachedResult;
    this.detachedResult = this.observer.getOptimisticResult(
      this.observer.options,
    );
    this.detachedState = this.client.getQueryCache().get(this.hash)?.state;
    return this.detachedResult;
  };

  /**
   * Only a reader that needs the read NOW (its committed eligibility at call
   * time) may refetch it; the result is projected and its own `refetch` is
   * this guarded one, never the observer's.
   */
  refetchFor = (readerId) => {
    const refetch = async (options) => {
      const allowed = Boolean(this.readers.get(readerId)?.enabled);
      const result = allowed
        ? await this.observer.refetch(options)
        : this.getSnapshot();
      return { ...result, data: projectOrUndefined(result.data), refetch };
    };
    return refetch;
  };
}

const ownersByClient = new WeakMap();
const membershipByClient = new WeakMap();

function membershipListenersOf(client) {
  let listeners = membershipByClient.get(client);
  if (!listeners) {
    listeners = new Set();
    membershipByClient.set(client, listeners);
  }
  return listeners;
}

function ownersOf(client) {
  let owners = ownersByClient.get(client);
  if (!owners) {
    owners = new Map();
    ownersByClient.set(client, owners);
    client.getQueryCache().subscribe((event) => {
      if (event?.type !== "removed") return;
      owners.get(event.query?.queryHash)?.onRemoved();
    });
  }
  return owners;
}

function ownerFor(client, { datasetId, runIds, baselineId }) {
  const params = rootCausesParams({ runIds, baselineId });
  const queryKey = [...analysisKey(datasetId), "root_causes", params];
  const hash = hashKey(queryKey);
  const owners = ownersOf(client);
  let owner = owners.get(hash);
  if (!owner) {
    owner = new RootCausesOwner(client, { datasetId, queryKey, hash, params });
    owners.set(hash, owner);
  }
  return owner;
}

/**
 * Read the root causes for these runs through the key's one owner.
 * `enabled: false` reads the cache only; it never starts, retries or
 * reports the read. `role` (ROOT_CAUSES_ROLE) says how this reader wants a
 * failure handled; `matches` narrows an inline role's refusal (defaults to
 * the incomplete-evidence refusal).
 * @returns the query result with `data` = `{pattern, causes}`.
 */
export function useRootCausesQuery(
  { datasetId, runIds, baselineId },
  { enabled = true, role = ROOT_CAUSES_ROLE.ORDINARY, matches } = {},
) {
  const client = useQueryClient();
  const runsKey = (runIds ?? []).join(",");
  const owner = useMemo(
    () => ownerFor(client, { datasetId, runIds, baselineId }),
    // runIds is keyed by its joined value, as the query key is.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [client, datasetId, runsKey, baselineId],
  );
  const needed =
    rootCausesEligible({ datasetId, runIds, baselineId }) && enabled !== false;
  const id = useId();
  // Publish permission before any layout effect can call a saved refetch.
  // This only updates membership; observer work stays outside this effect.
  useInsertionEffect(() => {
    owner.register(id, { role, enabled: needed, matches });
    return () => owner.unregister(id);
  }, [owner, id, role, needed, matches]);
  useEffect(() => () => owner.detachIfUnused(), [owner]);
  const result = useSyncExternalStore(
    owner.subscribe,
    owner.getSnapshot,
    owner.getSnapshot,
  );
  const raw = result.data;
  const data = useMemo(() => projectOrUndefined(raw), [raw]);
  const refetch = useMemo(() => owner.refetchFor(id), [owner, id]);
  // Before the first reader's demand is applied (after the commit), a
  // cold read that will start reports itself as loading, as React Query's
  // optimistic result does for a newly mounted enabled query.
  const coldStart =
    needed &&
    !(owner.attached && owner.enabled) &&
    result.status === "pending" &&
    result.fetchStatus === "idle";
  return useMemo(
    () => ({
      ...result,
      ...(coldStart && {
        fetchStatus: "fetching",
        isFetching: true,
        isLoading: true,
      }),
      data,
      refetch,
    }),
    [result, coldStart, data, refetch],
  );
}

/**
 * The analysis state one Compare Data host shows in its status line, read
 * only from the keys its OWN readers (role `compareDataRole(host)`) need
 * right now: "refused" when that read failed with the incomplete-evidence
 * refusal, "loading" while its first read is in flight, else null. Passive:
 * it never asks for the read, and a cached refusal no reader of this host
 * needs is not reported as current.
 * @param {{datasetId?: string, runIds?: string[], baselineId?: string}[]} keys
 * @param {string} role  this host's role, from compareDataRole(host)
 * @returns {"refused"|"loading"|null}
 */
export function useCompareDataAnalysisState(keys, role) {
  const client = useQueryClient();
  const hashes = (keys ?? [])
    .filter((k) => k && rootCausesEligible(k))
    .map((k) => hashKey(rootCausesKey(k)));
  const hashList = [...new Set(hashes)].join("|");
  const subscribe = useMemo(
    () => (listener) => {
      const membership = membershipListenersOf(client);
      membership.add(listener);
      const unsubscribeCache = client.getQueryCache().subscribe(listener);
      return () => {
        membership.delete(listener);
        unsubscribeCache();
      };
    },
    [client],
  );
  const read = () => {
    if (!hashList || !role) return null;
    const owners = ownersOf(client);
    let state = null;
    hashList.split("|").forEach((hash) => {
      const owner = owners.get(hash);
      if (!owner || state === "refused") return;
      let mine = null;
      owner.readers.forEach((r) => {
        if (r.enabled && r.role === role) mine = r;
      });
      if (!mine) return;
      const q = client.getQueryCache().get(hash)?.state;
      if (q?.error && (mine.matches ?? isIncompleteAnalysisEvidence)(q.error))
        state = "refused";
      else if (
        q &&
        q.data === undefined &&
        q.status !== "error" &&
        q.fetchStatus === "fetching"
      )
        state = "loading";
    });
    return state;
  };
  return useSyncExternalStore(subscribe, read, read);
}
