import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

export const GATEWAY_CREDITS_QUERY_KEY = ["gateway-credits", "summary"];

export function useGatewayCreditSummary({ enabled = true } = {}) {
  const url = endpoints.gateway?.managedCredits;
  return useQuery({
    queryKey: GATEWAY_CREDITS_QUERY_KEY,
    queryFn: async () => {
      if (!url) return null;
      const { data } = await axios.get(url);
      return data?.result ?? data ?? null;
    },
    enabled: Boolean(enabled && url),
    retry: false,
    staleTime: 30000,
    meta: { errorHandled: true },
  });
}
