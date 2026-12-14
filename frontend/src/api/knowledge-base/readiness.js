import { useContext } from "react";
import {
  QueryClient,
  QueryClientContext,
  useMutation,
  useQuery,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

const FALLBACK_QUERY_CLIENT = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});

export function useKnowledgeBaseReadiness(options = {}) {
  const existingClient = useContext(QueryClientContext);
  const queryClient = existingClient || FALLBACK_QUERY_CLIENT;
  const enabled = Boolean(existingClient) && (options.enabled ?? true);

  return useQuery(
    {
      queryKey: ["knowledge-base-readiness"],
      queryFn: async () => {
        const res = await axios.get(endpoints.knowledge.readiness);
        return res?.data?.result ?? { ready: true, message: "" };
      },
      staleTime: 30_000,
      retry: false,
      enabled,
      meta: { errorHandled: true },
    },
    queryClient,
  );
}

export function useRetryKnowledgeBaseFiles(options = {}) {
  const existingClient = useContext(QueryClientContext);
  const queryClient = existingClient || FALLBACK_QUERY_CLIENT;

  return useMutation(
    {
      mutationFn: async ({ kbId, fileIds }) => {
        const body = { kb_id: kbId };
        if (Array.isArray(fileIds) && fileIds.length > 0) {
          body.file_ids = fileIds;
        }
        const res = await axios.post(endpoints.knowledge.retryFiles, body);
        return res?.data?.result ?? res?.data;
      },
      meta: { errorHandled: true },
      ...options,
    },
    queryClient,
  );
}
