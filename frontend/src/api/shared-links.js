import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { refusePartialTrace } from "src/api/project/trace-detail-error";
import {
  createGuardKey,
  markCreatePending,
  markCreateSettled,
} from "src/components/share-dialog/createGuard";
import { isPermissionError } from "src/components/share-dialog/shareLinkHelpers";

const SHARED_LINKS_KEY = "shared-links";

// ---------------------------------------------------------------------------
// Queries
// ---------------------------------------------------------------------------

/**
 * Get shared links for a specific resource.
 * @param {string} resourceType - "trace" | "dashboard" | "eval_run" | etc.
 * @param {string} resourceId - UUID of the resource
 * @param {{ mine?: boolean, projectId?: string }} [options] - mine: only the caller's own links
 */
export const useGetSharedLinks = (
  resourceType,
  resourceId,
  { mine = false, projectId } = {},
) => {
  return useQuery({
    queryKey: projectId
      ? [SHARED_LINKS_KEY, resourceType, resourceId, mine, projectId]
      : [SHARED_LINKS_KEY, resourceType, resourceId, mine],
    queryFn: () =>
      axios.get(endpoints.sharedLinks.list, {
        params: {
          resource_type: resourceType,
          resource_id: resourceId,
          ...(mine && { mine: true }),
          ...(projectId && { project_id: projectId }),
        },
      }),
    select: (d) => {
      const body = d.data;
      // Handle { status, result: [...] } or raw array or paginated { results: [...] }
      if (Array.isArray(body)) return body;
      if (Array.isArray(body?.result)) return body.result;
      if (Array.isArray(body?.results)) return body.results;
      return [];
    },
    enabled: !!resourceType && !!resourceId,
    retry: false,
    staleTime: 30_000,
    meta: { errorHandled: true },
  });
};

/**
 * Get shared link detail (including ACL list).
 */
export const useGetSharedLinkDetail = (linkId) => {
  return useQuery({
    queryKey: [SHARED_LINKS_KEY, "detail", linkId],
    queryFn: () => axios.get(endpoints.sharedLinks.detail(linkId)),
    select: (d) => d.data?.result || d.data,
    enabled: !!linkId,
  });
};

/**
 * Resolve a share token (public endpoint).
 */
export const useResolveSharedLink = (token) => {
  const query = useQuery({
    queryKey: [SHARED_LINKS_KEY, "resolve", token],
    queryFn: () => axios.get(endpoints.sharedLinks.resolve(token)),
    select: (d) => d.data,
    enabled: !!token,
    retry: false,
    // Access can be revoked, expire or narrow at any time: every visit asks
    // the server again and nothing is kept once the page is left.
    staleTime: 0,
    gcTime: 0,
    refetchOnMount: "always",
    // The shared page shows its own screen per status; no global toast.
    meta: { errorHandled: true },
  });
  if (!token) return query;
  // Only a server decision made during this mount may render the resource;
  // until then a cached result reads as still loading.
  if (!query.isFetchedAfterMount) {
    return {
      ...query,
      data: undefined,
      isLoading: true,
      isError: false,
      error: null,
    };
  }
  // A refused reread wins over data from an earlier success.
  return query.isError ? { ...query, data: undefined } : query;
};

/**
 * A shared Error Feed issue's sidebar for the trace picked in Traces affected.
 */
export const useSharedIssueSidebar = (token, traceId) => {
  return useQuery({
    queryKey: [SHARED_LINKS_KEY, "issue-sidebar", token, traceId],
    queryFn: () =>
      axios.get(endpoints.sharedLinks.issueSidebar(token), {
        params: { trace_id: traceId },
      }),
    select: (d) => d.data?.result,
    enabled: !!token && !!traceId,
    retry: false,
  });
};

/**
 * One trace of a shared Error Feed issue, read through the issue's share token.
 * `acceptPartial` as in useGetTraceDetail.
 */
export const useSharedIssueTrace = (
  token,
  traceId,
  { clusterId, acceptPartial = false } = {},
) => {
  const query = useQuery({
    queryKey: [
      SHARED_LINKS_KEY,
      "issue-trace",
      token,
      traceId,
      clusterId,
    ].filter(Boolean),
    queryFn: () =>
      clusterId
        ? axios.get(endpoints.sharedLinks.issueTrace(token, traceId), {
            params: { cluster_id: clusterId },
          })
        : axios.get(endpoints.sharedLinks.issueTrace(token, traceId)),
    select: (d) => d.data?.result,
    enabled: !!token && !!traceId,
    retry: false,
  });
  return acceptPartial ? query : refusePartialTrace(query);
};

// ---------------------------------------------------------------------------
// Mutations
// ---------------------------------------------------------------------------

export const useCreateSharedLink = () => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (data) => axios.post(endpoints.sharedLinks.create, data),
    meta: { errorHandled: true },
    // Mutation-level callbacks run even if the dialog that sent the POST has
    // unmounted, so the resource stays guarded against a second create until
    // a later read (or the sending dialog) settles it.
    onMutate: (variables) => {
      markCreatePending(
        createGuardKey(
          variables.resource_type,
          variables.resource_id,
          variables.project_id,
        ),
      );
    },
    // A failed or lost response may still have committed a link: reread the
    // resource's links whatever the outcome — except HTTP 403, where the server
    // definitively refused permission and invalidating would loop on 403.
    onSettled: (_data, error, variables) => {
      const key = createGuardKey(
        variables.resource_type,
        variables.resource_id,
        variables.project_id,
      );
      if (isPermissionError(error)) {
        markCreateSettled(key, true);
        return;
      }
      markCreateSettled(key, false);
      queryClient.invalidateQueries({
        queryKey: [
          SHARED_LINKS_KEY,
          variables.resource_type,
          variables.resource_id,
        ],
      });
    },
  });
};

export const useUpdateSharedLink = () => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, operation, ...data }) => {
      const url = endpoints.sharedLinks.update(id);
      if (operation === "rotate") return axios.post(`${url}rotate/`, {});
      if (operation === "revoke") return axios.delete(url);
      return axios.patch(url, data);
    },
    meta: { errorHandled: true },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: [SHARED_LINKS_KEY] });
    },
  });
};

export const useDeleteSharedLink = () => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id) => axios.delete(endpoints.sharedLinks.delete(id)),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: [SHARED_LINKS_KEY] });
    },
  });
};

export const useReissueSharedLink = () => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id) =>
      axios.post(`${endpoints.sharedLinks.update(id)}reissue/`, {}),
    meta: { errorHandled: true },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: [SHARED_LINKS_KEY] });
    },
  });
};

export const useAddSharedLinkAccess = () => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ linkId, emails }) =>
      axios.post(endpoints.sharedLinks.addAccess(linkId), { emails }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: [SHARED_LINKS_KEY] });
    },
  });
};

export const useRemoveSharedLinkAccess = () => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ linkId, accessId }) =>
      axios.delete(endpoints.sharedLinks.removeAccess(linkId, accessId)),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: [SHARED_LINKS_KEY] });
    },
  });
};
