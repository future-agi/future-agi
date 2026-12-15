// Per-dataset access, audit trail, and workspace sharing policy queries.
// One query key per resource so the Access section, audit drawer, and
// useDatasetAccess() share one fetch.
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

// api/shared-links.js keys its queries under "shared-links" (not exported).
const SHARED_LINKS_KEY = "shared-links";

export const datasetAccessKey = (datasetId) => ["dataset-access", datasetId];
export const sharingPolicyKey = (workspaceId) => [
  "sharing-policy",
  workspaceId,
];
export const auditKey = (params) => ["audit", params];

/** Whether this build has the audit log route; without it nothing is read. */
const accessUrl = (datasetId) =>
  datasetId
    ? endpoints.develop?.w4?.access?.(datasetId) ??
      endpoints.develop?.datasetAccess?.(datasetId)
    : null;
const auditUrl = () =>
  endpoints.develop?.w4?.audit ?? endpoints.develop?.auditLog;
const sharingPolicyUrl = (workspaceId) =>
  workspaceId
    ? endpoints.develop?.w4?.sharingPolicy?.(workspaceId) ??
      endpoints.develop?.workspaceSharingPolicy?.(workspaceId)
    : null;

export const isAuditLogConfigured = () => Boolean(auditUrl());

/**
 * GET /model-hub/datasets/{id}/access/
 */
export const useDatasetAccessQuery = (datasetId, options = {}) => {
  const url = accessUrl(datasetId);
  return useQuery({
    queryKey: datasetAccessKey(datasetId),
    queryFn: () => axios.get(url),
    select: (res) => res.data,
    staleTime: 15_000,
    meta: { errorHandled: true },
    ...options,
    enabled: Boolean(url && datasetId) && (options.enabled ?? true),
  });
};

/** PUT {workspace_level?, grants?, dismiss_requests?} -> the access view. */
export const useUpdateDatasetAccess = (datasetId) => {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body) => {
      const url = accessUrl(datasetId);
      if (!url)
        return Promise.reject(
          new Error("Dataset access endpoint is not configured."),
        );
      return axios.put(url, body);
    },
    meta: { errorHandled: true },
    onSuccess: (res) => {
      qc.setQueryData(datasetAccessKey(datasetId), res);
      qc.invalidateQueries({ queryKey: ["audit"] });
    },
  });
};

/** POST {request: perm} -> {requested}. */
export const useRequestDatasetAccess = (datasetId) => {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (perm) => {
      const url = accessUrl(datasetId);
      if (!url)
        return Promise.reject(
          new Error("Dataset access endpoint is not configured."),
        );
      return axios.post(url, { request: perm });
    },
    meta: { errorHandled: true },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: datasetAccessKey(datasetId) });
      qc.invalidateQueries({ queryKey: ["audit"] });
    },
  });
};

/** GET audit log with scope/action/actor/period filters. */
export const useAuditQuery = (params, options = {}) => {
  const url = auditUrl();
  return useQuery({
    queryKey: auditKey(params),
    queryFn: () => axios.get(url, { params }),
    select: (res) => res.data,
    meta: { errorHandled: true },
    ...options,
    enabled: Boolean(url && params?.scope) && (options.enabled ?? true),
  });
};

/** GET workspace sharing policy. */
export const useSharingPolicyQuery = (workspaceId, options = {}) => {
  const url = sharingPolicyUrl(workspaceId);
  return useQuery({
    queryKey: sharingPolicyKey(workspaceId),
    queryFn: () => axios.get(url),
    select: (res) => res.data,
    meta: { errorHandled: true },
    ...options,
    enabled: Boolean(url && workspaceId) && (options.enabled ?? true),
  });
};

/** PUT {public_links?, max_days?} -> the policy. */
export const useUpdateSharingPolicy = (workspaceId) => {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body) => {
      const url = sharingPolicyUrl(workspaceId);
      if (!url)
        return Promise.reject(
          new Error("Workspace sharing policy endpoint is not configured."),
        );
      return axios.put(url, body);
    },
    meta: { errorHandled: true },
    onSuccess: (res) => {
      qc.setQueryData(sharingPolicyKey(workspaceId), res);
      qc.invalidateQueries({ queryKey: ["audit"] });
      // The policy governs every link: whether it opens, when it closes.
      qc.invalidateQueries({ queryKey: [SHARED_LINKS_KEY] });
    },
  });
};

/** The audit read page by page (the server's `next_cursor`). */
export const useAuditInfinite = (params, options = {}) => {
  const url = auditUrl();
  return useInfiniteQuery({
    queryKey: [...auditKey(params), "pages"],
    queryFn: ({ pageParam }) =>
      axios.get(url, {
        params: { ...params, ...(pageParam ? { cursor: pageParam } : {}) },
      }),
    initialPageParam: null,
    getNextPageParam: (last) => last?.data?.next_cursor ?? undefined,
    meta: { errorHandled: true },
    ...options,
    enabled: Boolean(url && params?.scope) && (options.enabled ?? true),
  });
};

/** Export every matching entry, or reject without saving a partial file. */
export async function fetchAllAudit(params, { maxPages = Infinity } = {}) {
  const url = auditUrl();
  if (!url) throw new Error("Audit log endpoint is not configured.");
  const out = [];
  const cursors = new Set();
  const filters = { ...params };
  delete filters.cursor;
  let cursor = null;
  let total;
  for (let i = 0; i < maxPages; i += 1) {
    // eslint-disable-next-line no-await-in-loop
    const res = await axios.get(url, {
      params: { ...filters, page_size: 100, ...(cursor ? { cursor } : {}) },
    });
    const data = res?.data;
    if (
      !Array.isArray(data?.entries) ||
      !Number.isSafeInteger(data.total) ||
      data.total < 0 ||
      (data.next_cursor !== null &&
        (typeof data.next_cursor !== "string" || !data.next_cursor))
    )
      throw new Error("Audit export returned an invalid page. Please retry.");
    total ??= data.total;
    out.push(...data.entries);
    if (total !== data.total || out.length > total)
      throw new Error("Audit history changed during export. Please retry.");
    cursor = data.next_cursor;
    if (cursor === null) {
      if (out.length !== total)
        throw new Error("Audit history changed during export. Please retry.");
      return out;
    }
    if (!data.entries.length || cursors.has(cursor))
      throw new Error("Audit export pagination did not advance. Please retry.");
    cursors.add(cursor);
  }
  throw new Error(
    "Audit export exceeded the page limit. No partial file was saved.",
  );
}
