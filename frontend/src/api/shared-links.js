import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

const SHARED_LINKS_KEY = "shared-links";

// ---------------------------------------------------------------------------
// Queries
// ---------------------------------------------------------------------------

/**
 * Get shared links for a specific resource.
 * @param {string} resourceType - "trace" | "dashboard" | "eval_run" | etc.
 * @param {string} resourceId - UUID of the resource
 */
export const useGetSharedLinks = (resourceType, resourceId) => {
  return useQuery({
    queryKey: [SHARED_LINKS_KEY, resourceType, resourceId],
    queryFn: () =>
      axios.get(endpoints.sharedLinks.list, {
        params: { resource_type: resourceType, resource_id: resourceId },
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
  return useQuery({
    queryKey: [SHARED_LINKS_KEY, "resolve", token],
    queryFn: () => axios.get(endpoints.sharedLinks.resolve(token)),
    select: (d) => d.data,
    enabled: !!token,
    retry: false,
    // The shared page shows its own screen per status; no global toast.
    meta: { errorHandled: true },
  });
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
 */
export const useSharedIssueTrace = (token, traceId, { clusterId } = {}) => {
  return useQuery({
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
};

// ---------------------------------------------------------------------------
// Mutations
// ---------------------------------------------------------------------------

export const useCreateSharedLink = () => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (data) => axios.post(endpoints.sharedLinks.create, data),
    meta: { errorHandled: true },
    onSuccess: (_, variables) => {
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
    mutationFn: ({ id, ...data }) =>
      axios.patch(endpoints.sharedLinks.update(id), data),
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
