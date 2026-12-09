// W4-5 per-dataset access, W4-7 audit and the W4-6 workspace sharing policy
// (W4-SCOPE §6; MOCK/CONTRACT.md "W4"). One query key per resource, so the
// Access section, the audit drawer and every gate that reads
// useDatasetAccess() share one fetch.
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { datasetAccessOffered } from "src/sections/common/Collab/routeOffer";

// api/shared-links.js keys its queries under "shared-links" (not exported).
const SHARED_LINKS_KEY = "shared-links";

export const datasetAccessKey = (datasetId) => [
  "w4",
  "dataset-access",
  datasetId,
];
export const sharingPolicyKey = (workspaceId) => [
  "w4",
  "sharing-policy",
  workspaceId,
];
export const auditKey = (params) => ["w4", "audit", params];

/**
 * GET /model-hub/datasets/{id}/access/. Not read where this build has no
 * access route: the page then behaves as when the read fails (the access
 * gates stay open, manage withheld; the Access section is absent).
 */
export const useDatasetAccessQuery = (datasetId, options = {}) =>
  useQuery({
    queryKey: datasetAccessKey(datasetId),
    queryFn: () => axios.get(endpoints.develop.w4.access(datasetId)),
    select: (res) => res.data,
    staleTime: 15_000,
    meta: { errorHandled: true },
    ...options,
    enabled: (options.enabled ?? Boolean(datasetId)) && datasetAccessOffered(),
  });

/** PUT {workspace_level?, grants?, dismiss_requests?} -> the access view. */
export const useUpdateDatasetAccess = (datasetId) => {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body) =>
      axios.put(endpoints.develop.w4.access(datasetId), body),
    meta: { errorHandled: true },
    onSuccess: (res) => {
      qc.setQueryData(datasetAccessKey(datasetId), res);
      qc.invalidateQueries({ queryKey: ["w4", "audit"] });
    },
  });
};

/** POST {request: perm} -> {requested}. */
export const useRequestDatasetAccess = (datasetId) => {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (perm) =>
      axios.post(endpoints.develop.w4.access(datasetId), { request: perm }),
    meta: { errorHandled: true },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: datasetAccessKey(datasetId) });
      qc.invalidateQueries({ queryKey: ["w4", "audit"] });
    },
  });
};

/** GET /model-hub/audit/?scope=&action=&actor=&since=&until=&cursor=&page_size= */
export const useAuditQuery = (params, options = {}) =>
  useQuery({
    queryKey: auditKey(params),
    queryFn: () => axios.get(endpoints.develop.w4.audit, { params }),
    select: (res) => res.data,
    enabled: Boolean(params?.scope),
    meta: { errorHandled: true },
    ...options,
  });

/** GET /model-hub/workspaces/{id}/sharing-policy/ */
export const useSharingPolicyQuery = (workspaceId, options = {}) =>
  useQuery({
    queryKey: sharingPolicyKey(workspaceId),
    queryFn: () => axios.get(endpoints.develop.w4.sharingPolicy(workspaceId)),
    select: (res) => res.data,
    enabled: Boolean(workspaceId),
    meta: { errorHandled: true },
    ...options,
  });

/** PUT {public_links?, max_days?} -> the policy. */
export const useUpdateSharingPolicy = (workspaceId) => {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body) =>
      axios.put(endpoints.develop.w4.sharingPolicy(workspaceId), body),
    meta: { errorHandled: true },
    onSuccess: (res) => {
      qc.setQueryData(sharingPolicyKey(workspaceId), res);
      qc.invalidateQueries({ queryKey: ["w4", "audit"] });
      // The policy governs every link: whether it opens, when it closes.
      qc.invalidateQueries({ queryKey: [SHARED_LINKS_KEY] });
    },
  });
};

/** The audit read page by page (the server's `next_cursor`). */
export const useAuditInfinite = (params, options = {}) =>
  useInfiniteQuery({
    queryKey: [...auditKey(params), "pages"],
    queryFn: ({ pageParam }) =>
      axios.get(endpoints.develop.w4.audit, {
        params: { ...params, ...(pageParam ? { cursor: pageParam } : {}) },
      }),
    initialPageParam: null,
    getNextPageParam: (last) => last?.data?.next_cursor ?? undefined,
    enabled: Boolean(params?.scope),
    meta: { errorHandled: true },
    ...options,
  });

/** Export every matching entry, or reject without saving a partial file. */
export async function fetchAllAudit(params, { maxPages = Infinity } = {}) {
  const out = [];
  const cursors = new Set();
  const filters = { ...params };
  delete filters.cursor;
  let cursor = null;
  let total;
  for (let i = 0; i < maxPages; i += 1) {
    // eslint-disable-next-line no-await-in-loop
    const res = await axios.get(endpoints.develop.w4.audit, {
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
