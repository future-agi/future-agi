import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios from "src/utils/axios";

import { MCP_API } from "../api";

// Under the gateway/mcp namespace: every registry read and write uses it.
export const REGISTRY_QUERY_KEY = ["gateway", "mcp", "registry"];

// Page sizes the list offers; the API takes up to 200 a page
// (max_page_size).
export const REGISTRY_PAGE_SIZES = [50, 100, 200];
export const REGISTRY_PAGE_SIZE = 200;

// One page of the registry entries the caller may see
// (GET /agentcc/mcp-registry/?page=&limit=): the org's own and the approved
// ones mirrored from the official registry. `page` counts from 1. The last
// page stays on screen while the next one loads.
export function useMCPRegistry({ page = 1, limit = REGISTRY_PAGE_SIZE } = {}) {
  return useQuery({
    queryKey: [...REGISTRY_QUERY_KEY, { page, limit }],
    queryFn: async () => {
      const { data } = await axios.get(MCP_API.registry, {
        params: { page, limit },
      });
      const count = data?.count ?? 0;
      return {
        rows: data?.results || [],
        count,
        page: data?.current_page ?? page,
        totalPages: data?.total_pages ?? Math.max(1, Math.ceil(count / limit)),
      };
    },
    placeholderData: keepPreviousData,
    staleTime: 15000,
  });
}

function useRegistryWrite(mutationFn) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn,
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: REGISTRY_QUERY_KEY }),
  });
}

export function useCreateRegistryEntry() {
  return useRegistryWrite(async (body) => {
    const { data } = await axios.post(MCP_API.registry, body);
    return data?.result;
  });
}

export function useUpdateRegistryEntry() {
  return useRegistryWrite(async ({ id, body }) => {
    const { data } = await axios.patch(MCP_API.registryEntry(id), body);
    return data?.result;
  });
}

export function useRemoveRegistryEntry() {
  return useRegistryWrite(async (id) => {
    const { data } = await axios.delete(MCP_API.registryEntry(id));
    return data?.result;
  });
}
