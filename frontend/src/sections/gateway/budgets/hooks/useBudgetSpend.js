import { useContext } from "react";
import { QueryClient, QueryClientContext, useQueries } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";

const SPEND_SUMMARY = apiPath("/agentcc/spend-summary/");
const EMPTY = { total_spend: 0, per_key: {}, per_user: {}, per_model: {} };
const FALLBACK_QUERY_CLIENT = new QueryClient();

export function canonicalBudgetPeriod(period) {
  switch (String(period || "").toLowerCase()) {
    case "daily":
    case "weekly":
    case "monthly":
    case "total":
      return String(period).toLowerCase();
    default:
      return "monthly";
  }
}

export function useBudgetSpend(periods) {
  const activeClient = useContext(QueryClientContext);
  const uniquePeriods = activeClient
    ? Array.from(new Set((periods || []).map((p) => canonicalBudgetPeriod(p))))
    : [];
  const results = useQueries(
    {
      queries: uniquePeriods.map((period) => ({
        queryKey: ["agentcc-budget-spend", period],
        queryFn: async () => {
          const { data } = await axios.get(SPEND_SUMMARY, {
            params: { period },
          });
          const orgs = data?.result?.orgs || {};
          return Object.values(orgs)[0] || EMPTY;
        },
        staleTime: 30000,
        retry: false,
      })),
    },
    activeClient || FALLBACK_QUERY_CLIENT,
  );

  const data = {};
  uniquePeriods.forEach((period, i) => {
    if (results[i]?.data) data[period] = results[i].data;
  });
  return {
    data,
    isLoading: results.some((r) => r.isLoading),
    isError: results.some((r) => r.isError),
  };
}
