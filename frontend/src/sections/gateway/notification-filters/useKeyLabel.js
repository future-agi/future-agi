import { useContext, useMemo } from "react";
import {
  QueryClient,
  QueryClientContext,
  useQuery,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

import { keyChoices, keyLabeler } from "./filterModel";

// A client that never fetches, for a page rendered without a
// QueryClientProvider (a component test): it just shows the stored values.
const NO_CLIENT = new QueryClient();

function keyList(result) {
  if (Array.isArray(result)) return result;
  for (const field of ["keys", "results", "items", "table"]) {
    if (Array.isArray(result?.[field])) return result[field];
  }
  return [];
}

/**
 * How a filter's stored api_keys value reads in a list row: the key's name
 * for a gateway key id the org has, anything else as stored. Under the API
 * keys query key, so a key change refreshes it.
 */
export default function useKeyLabel() {
  const client = useContext(QueryClientContext);
  const { data } = useQuery(
    {
      queryKey: ["agentcc-api-keys", "notification-filter-labels"],
      queryFn: async () => {
        const { data: body } = await axios.get(endpoints.gateway.apiKeys);
        return keyChoices(keyList(body?.result));
      },
      enabled: Boolean(client),
      staleTime: 30000,
      meta: { errorHandled: true },
    },
    client ?? NO_CLIENT,
  );
  return useMemo(() => keyLabeler(data || []), [data]);
}
