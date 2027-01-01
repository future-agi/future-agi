import { useQueries } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";

const SPEND_SUMMARY = apiPath("/agentcc/spend-summary/");

const EMPTY = { total_spend: 0, per_key: {}, per_user: {}, per_model: {} };

// The spend for each budget period (GET /agentcc/spend-summary/, which answers a
// console session with its own organization only): {period: {total_spend,
// per_key, ..., organization_spend, tag_spend}}. For an Owner or Admin
// total_spend is the organization's, from the request logs, and tag_spend what
// the gateway counted for each tag budget (tag_spend_since: from when, where the
// amount of the whole period is not known). For a member total_spend has the own
// calls only, and organization_spend is there when Analytics shows it as well.
export function useBudgetSpend(periods) {
  const results = useQueries({
    queries: (periods || []).map((period) => ({
      queryKey: ["agentcc-budget-spend", period],
      queryFn: async () => {
        const { data } = await axios.get(SPEND_SUMMARY, {
          params: { period },
        });
        const result = data?.result || {};
        const org = Object.values(result.orgs || {})[0] || EMPTY;
        return {
          ...org,
          // Only a server that reports the gateway's live figures has these,
          // on the organization or beside it.
          resets_at:
            org.resets_at ??
            org.reset_at ??
            result.resets_at ??
            result.reset_at ??
            null,
          in_flight_hold_usd:
            org.in_flight_hold_usd ?? result.in_flight_hold_usd ?? null,
          organization_spend: result.organization_spend,
          tag_spend: result.tag_spend || {},
          tag_spend_since: result.tag_spend_since || {},
        };
      },
      staleTime: 30000,
    })),
  });

  const data = {};
  (periods || []).forEach((period, i) => {
    if (results[i]?.data) data[period] = results[i].data;
  });
  return {
    data,
    isLoading: results.some((r) => r.isLoading),
    isError: results.some((r) => r.isError),
  };
}
