import type { QueryClient } from "@tanstack/react-query";
import { agentKeys } from "src/api/agents/agentKeys";

export const SIMULATE_ENVIRONMENTS_KEY = ["simulate-environments"] as const;
// The prefix every page of the list shares: invalidating it refetches whatever
// page is currently shown.
export const myEnvironmentsListKey = () =>
  [...SIMULATE_ENVIRONMENTS_KEY, "list"] as const;

export const refreshEnvironmentViews = (
  queryClient: Pick<QueryClient, "invalidateQueries">,
) =>
  Promise.all([
    queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() }),
    queryClient.invalidateQueries({ queryKey: agentKeys.allEnvironments }),
    queryClient.invalidateQueries({ queryKey: agentKeys.details }),
  ]);
