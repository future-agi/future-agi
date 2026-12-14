// Round 3 hooks (R3 G0 §B10; wire shapes in src/_mock/prototype/CONTRACT.md
// "Round 3" and fixtures/world/r3Shapes.js). Frozen API: useTaskCompare,
// useTaskReview, useTaskReviewMutation, useSavedViews and the query keys.
import { useContext, useMemo } from "react";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { serializeTrials } from "src/sections/common/Analysis/analysisLinks";
import { isRealBackend } from "src/sections/develop/realBackendCaps";
import { taskCompareServed } from "./taskCompareServed";

const csv = (ids) => (ids ?? []).filter(Boolean).join(",");

// ------------------------------------------------------------------ keys

export const taskCompareKey = (datasetId, params) => [
  "r3",
  "task-compare",
  datasetId,
  params ?? {},
];
export const taskReviewKey = (datasetId, params) => [
  "r3",
  "task-review",
  datasetId,
  params ?? {},
];
export const savedViewsKey = (surface, scopeId) => [
  "r3",
  "saved-views",
  surface,
  scopeId ?? null,
];

// ---------------------------------------------------------- task compare

/**
 * GET the side-by-side payload for one task (TaskCompareResponse).
 * @param {{datasetId: string, rowId: string, runIds: string[],
 *   trials?: Object<string, number>}} args
 * @param {object} [opts]  react-query options (`enabled`, …)
 */
export function useTaskCompare(
  { datasetId, rowId, runIds, trials },
  opts = {},
) {
  const runs = csv(runIds);
  const trial = serializeTrials(trials ?? {});
  const params = { row: rowId, runs, ...(trial ? { trials: trial } : {}) };
  const { enabled = true, ...rest } = opts;
  return useQuery({
    queryKey: taskCompareKey(datasetId, params),
    queryFn: () =>
      axios.get(endpoints.develop.r3.taskCompare(datasetId), { params }),
    select: (res) => res.data?.result,
    // Where the server has no side-by-side read, nothing is asked for.
    enabled:
      taskCompareServed() && Boolean(datasetId && rowId && runs) && enabled,
    placeholderData: keepPreviousData,
    staleTime: 30_000,
    ...rest,
  });
}

/** GET the per-user review state of one task (TaskReviewResponse). */
export function useTaskReview({ datasetId, rowId, runIds }, opts = {}) {
  const params = { row: rowId, runs: csv(runIds) };
  const { enabled = true, ...rest } = opts;
  return useQuery({
    queryKey: taskReviewKey(datasetId, params),
    queryFn: () =>
      axios.get(endpoints.develop.r3.taskReview(datasetId), { params }),
    select: (res) => res.data?.result,
    enabled:
      taskCompareServed() &&
      Boolean(datasetId && rowId && params.runs) &&
      enabled,
    ...rest,
  });
}

/**
 * POST a review write: mutate({datasetId, row_id, run_ids, viewed?,
 * flagged?, verdict?, note?}) → TaskReviewResponse. Updates the cache.
 */
export function useTaskReviewMutation(options = {}) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ datasetId, ...body }) =>
      axios
        .post(endpoints.develop.r3.taskReview(datasetId), body)
        .then((res) => res.data?.result),
    ...options,
    onSuccess: (result, vars, ctx) => {
      const params = { row: vars.row_id, runs: csv(vars.run_ids) };
      queryClient.setQueryData(taskReviewKey(vars.datasetId, params), {
        data: { status: true, result },
      });
      queryClient.invalidateQueries({
        queryKey: ["r3", "task-review", vars.datasetId],
      });
      options.onSuccess?.(result, vars, ctx);
    },
  });
}

// ------------------------------------------------------------ saved views

/** What a page shows when this server keeps no saved views for it. */
export const SAVED_VIEWS_NOT_STORED =
  "Saving views on this page: Not available in this release. To keep this view, use Copy link to this view. Inside a dataset, the grid saves views.";

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const DATASET_LIST_SURFACE = "datasetList";
const LOCAL_SAVED_VIEWS_FALLBACK = new Map();

function localSavedViewsKey(surface, orgId, workspaceId) {
  return `fa.savedViews.${surface}.${orgId ?? "default"}.${workspaceId ?? "default"}`;
}

function readLocalSavedViews(storageKey) {
  try {
    const raw = window?.localStorage?.getItem(storageKey);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) return parsed;
    }
    return [];
  } catch {
    return LOCAL_SAVED_VIEWS_FALLBACK.get(storageKey) ?? [];
  }
}

function writeLocalSavedViews(storageKey, records) {
  try {
    window?.localStorage?.setItem(storageKey, JSON.stringify(records));
  } catch {
    LOCAL_SAVED_VIEWS_FALLBACK.set(storageKey, records);
  }
}

function nextLocalViewId() {
  if (typeof globalThis.crypto?.randomUUID === "function") {
    return globalThis.crypto.randomUUID();
  }
  return `lv-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

function toPublicLocalView(record, userId) {
  const mine =
    record.owner_id == null || userId == null
      ? true
      : String(record.owner_id) === String(userId);
  return {
    id: record.id,
    surface: record.surface,
    scope: record.scope ?? "",
    name: record.name,
    state: record.state ?? {},
    shared: Boolean(record.shared),
    mine,
    can_delete: mine || Boolean(record.shared),
    created_by: record.created_by || "You",
    created_at: record.created_at,
  };
}

function visibleLocalSavedViews(storageKey, userId) {
  return readLocalSavedViews(storageKey)
    .filter(
      (record) =>
        !record.deleted &&
        (Boolean(record.shared) ||
          record.owner_id == null ||
          userId == null ||
          String(record.owner_id) === String(userId)),
    )
    .map((record) => toPublicLocalView(record, userId));
}

/**
 * Whether this surface uses workspace-scoped browser persistence on the real
 * backend (the server's `/r3/saved-views/` persists dataset-scoped `"grid"`
 * views by UUID; dataset list views are workspace-scoped with zero migrations).
 */
export function isLocalSavedViewsSurface(surface, real = isRealBackend()) {
  return Boolean(real && surface === DATASET_LIST_SURFACE);
}

/**
 * Whether saved views are available for `surface` in `scopeId`. On the real
 * backend: `"grid"` with a dataset UUID (server-persisted) and `"datasetList"`
 * (workspace-scoped persistence). Every other real surface answers 400 on the
 * server, so it is never asked. The prototype world serves every surface.
 */
export function savedViewsServed(surface, scopeId, real = isRealBackend()) {
  if (!surface) return false;
  if (!real) return surface !== "grid" || Boolean(scopeId);
  if (surface === DATASET_LIST_SURFACE) return true;
  return surface === "grid" && UUID_RE.test(String(scopeId ?? ""));
}

/**
 * Saved views of a surface in a scope (usually a dataset): the user's own
 * plus every view shared with the workspace (W9 A0: each carries `shared`,
 * `mine` and `can_delete`).
 * @returns {{views: SavedView[], isLoading: boolean,
 *   create: (name: string, state: object, opts?: {shared?: boolean}) => Promise<SavedView>,
 *   remove: (id: string) => Promise,
 *   restore: (id: string) => Promise<SavedView>, isSaving: boolean}}
 *   `restore` (W9) brings a deleted view back as it was (same id, author
 *   and created_at): the delete toast's Undo.
 */
export function useSavedViews(surface, scopeId) {
  const queryClient = useQueryClient();
  const served = savedViewsServed(surface, scopeId);
  const local = isLocalSavedViewsSurface(surface);
  // A page that asks for saved views this server does not keep: no request,
  // and the menu says so (`notStored`) instead of failing.
  const notStored = Boolean(surface) && !served;
  const auth = useContext(AuthContext);
  const { currentOrganizationId } = useOrganization();
  const { currentWorkspaceId } = useWorkspace();
  const userId = auth?.user?.id ?? null;
  const userName = auth?.user?.name || auth?.user?.email || "You";
  const storageKey = localSavedViewsKey(
    surface,
    currentOrganizationId,
    currentWorkspaceId,
  );
  const key = [
    ...savedViewsKey(surface, scopeId),
    userId,
    currentOrganizationId,
    currentWorkspaceId,
  ];
  const list = useQuery({
    queryKey: key,
    queryFn: async () => {
      if (local) {
        return {
          data: {
            status: true,
            result: { results: visibleLocalSavedViews(storageKey, userId) },
          },
        };
      }
      const response = await axios.get(endpoints.develop.r3.savedViews, {
        params: { surface, scope: scopeId ?? "" },
      });
      if (surface !== "grid") return response;
      const results = [...response.data.result.results];
      const seen = new Set();
      let after = response.data.result.next;
      while (after) {
        if (seen.has(after))
          throw new Error("Saved view pagination did not advance.");
        seen.add(after);
        const page = await axios.get(endpoints.develop.r3.savedViews, {
          params: { surface, scope: scopeId, after },
        });
        results.push(...page.data.result.results);
        after = page.data.result.next;
      }
      return { ...response, data: { ...response.data, result: { results } } };
    },
    select: (res) => res.data?.result?.results ?? [],
    initialData: local
      ? () => ({
          data: {
            status: true,
            result: { results: visibleLocalSavedViews(storageKey, userId) },
          },
        })
      : undefined,
    enabled: served,
    retry: false,
    // Saved views are optional on every page: a refused read is returned as
    // `loadError` for the menu to show, never an error toast over the page.
    meta: { errorHandled: true },
    staleTime: 30_000,
  });
  const syncLocalCache = () => {
    queryClient.setQueryData(key, {
      data: {
        status: true,
        result: { results: visibleLocalSavedViews(storageKey, userId) },
      },
    });
  };
  const create = useMutation({
    mutationFn: async ({ name, state, shared }) => {
      if (notStored) return Promise.reject(new Error(SAVED_VIEWS_NOT_STORED));
      if (local) {
        const trimmed = String(name ?? "").trim();
        const records = readLocalSavedViews(storageKey);
        const duplicate = records.some(
          (r) =>
            !r.deleted &&
            r.name === trimmed &&
            String(r.owner_id ?? "") === String(userId ?? ""),
        );
        if (duplicate) {
          const err = new Error("A view with that name already exists.");
          err.statusCode = 409;
          err.response = {
            status: 409,
            data: { result: "A view with that name already exists." },
          };
          throw err;
        }
        const record = {
          id: nextLocalViewId(),
          surface,
          scope: scopeId ?? "",
          name: trimmed,
          state: state ?? {},
          shared: Boolean(shared),
          deleted: false,
          owner_id: userId,
          created_by: userName,
          created_at: new Date().toISOString(),
        };
        writeLocalSavedViews(storageKey, [...records, record]);
        return toPublicLocalView(record, userId);
      }
      return axios
        .post(endpoints.develop.r3.savedViews, {
          surface,
          scope: scopeId ?? "",
          name,
          state,
          ...(shared ? { shared: true } : {}),
        })
        .then((res) => res.data?.result);
    },
    onSuccess: () => {
      if (local) syncLocalCache();
      return queryClient.invalidateQueries({ queryKey: key });
    },
  });
  const remove = useMutation({
    mutationFn: async (id) => {
      if (local) {
        const records = readLocalSavedViews(storageKey);
        const updated = records.map((r) =>
          r.id === id ? { ...r, deleted: true } : r,
        );
        writeLocalSavedViews(storageKey, updated);
        return { id };
      }
      return axios
        .delete(endpoints.develop.r3.savedView(id))
        .then((res) => res.data?.result);
    },
    onSuccess: () => {
      if (local) syncLocalCache();
      return queryClient.invalidateQueries({ queryKey: key });
    },
  });
  const restore = useMutation({
    mutationFn: async (id) => {
      if (local) {
        const records = readLocalSavedViews(storageKey);
        const target = records.find((r) => r.id === id);
        if (!target) {
          const err = new Error("Couldn't find the deleted view.");
          err.statusCode = 404;
          throw err;
        }
        const conflict = records.some(
          (r) =>
            !r.deleted &&
            r.id !== id &&
            r.name === target.name &&
            String(r.owner_id ?? "") === String(target.owner_id ?? ""),
        );
        if (conflict) {
          const msg = `A view named "${target.name}" already exists.`;
          const err = new Error(msg);
          err.statusCode = 400;
          err.result = msg;
          err.response = { status: 400, data: { result: msg } };
          throw err;
        }
        const updated = records.map((r) =>
          r.id === id ? { ...r, deleted: false } : r,
        );
        writeLocalSavedViews(storageKey, updated);
        return toPublicLocalView({ ...target, deleted: false }, userId);
      }
      return axios
        .post(endpoints.develop.r3.savedViews, {
          restore_id: id,
          ...(surface === "grid" ? { surface, scope: scopeId } : {}),
        })
        .then((res) => res.data?.result);
    },
    onSuccess: () => {
      if (local) syncLocalCache();
      return queryClient.invalidateQueries({ queryKey: key });
    },
  });
  const views = useMemo(() => list.data ?? [], [list.data]);
  return {
    views,
    isLoading: served && list.isLoading,
    loadError: list.error,
    notStored,
    reload: list.refetch,
    create: (name, state, { shared } = {}) =>
      create.mutateAsync({ name, state, shared }),
    remove: (id) => remove.mutateAsync(id),
    restore: (id) => restore.mutateAsync(id),
    isSaving: create.isPending,
  };
}
