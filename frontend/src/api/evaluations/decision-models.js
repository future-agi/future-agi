import { useContext } from "react";
import { z } from "zod";
import {
  QueryClient,
  QueryClientContext,
  useQuery,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { ModelHubApiModelsListListResponse } from "src/generated/api-contracts/api.zod";

const decisionConnectionSchema = z.object({
  model_name: z.string().min(1),
  provider: z.string().min(1),
  label: z.string().min(1),
  is_available: z.boolean(),
  credential_mode: z.string().nullish(),
  payer: z.string().nullish(),
});

// The endpoint also serves ordinary model rows. For this explicit query, the
// generated decision fields must all be present before entering the cache.
const decisionGroupSchema =
  ModelHubApiModelsListListResponse.shape.results.element
    .extend({
      connections: z.array(decisionConnectionSchema),
    })
    .required({
      label: true,
      author: true,
      version: true,
      question_types: true,
      min_choices: true,
      max_choices: true,
      max_state_bytes: true,
      notice: true,
      unavailable_reason: true,
      connections: true,
    })
    .refine(
      (group) => group.type === "decision" && group.connections.length > 0,
    );
const decisionCatalogSchema = ModelHubApiModelsListListResponse.extend({
  results: decisionGroupSchema.array(),
});

export const decisionModelsQueryKey = ["eval-decision-models"];

// Fallback client used only when called outside a QueryClientProvider (for
// example standalone unit tests); queries remain disabled without a provider.
const NOOP_QUERY_CLIENT = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});

export default function useDecisionModels(enabled = true, options = {}) {
  const queryClient = useContext(QueryClientContext);
  const canQuery = Boolean(queryClient && endpoints?.develop?.modelList);
  return useQuery(
    {
      queryKey: decisionModelsQueryKey,
      queryFn: async () => {
        const response = await axios.get(endpoints.develop.modelList, {
          params: { model_type: "decision", limit: 100 },
        });
        return decisionCatalogSchema.parse(response.data).results;
      },
      staleTime: 60 * 1000,
      ...options,
      enabled: canQuery && Boolean(enabled),
    },
    queryClient ?? NOOP_QUERY_CLIENT,
  );
}
