import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  applyConfigPlan,
  createPromotePlan,
  createRollbackPlan,
  fetchConfigPlanDetail,
  fetchConfigPlans,
  fetchWorkspaceConfigState,
  type ConfigPlan,
  type ConfigPlanList,
  type WorkspaceConfigState,
} from "./api";

export const WORKSPACE_CONFIG_KEYS = {
  all: ["workspace-config"] as const,
  state: (workspaceId: string | null) =>
    ["workspace-config", "state", workspaceId] as const,
  pendingPlans: (workspaceId: string | null) =>
    ["workspace-config", "plans", "pending", workspaceId] as const,
  appliedPlans: (workspaceId: string | null) =>
    ["workspace-config", "plans", "applied", workspaceId] as const,
  planDetail: (workspaceId: string | null, ref: string | null) =>
    ["workspace-config", "plan", workspaceId, ref] as const,
};

export function useWorkspaceConfigState(
  workspaceId: string | null,
  enabled = true,
) {
  return useQuery<WorkspaceConfigState>({
    queryKey: WORKSPACE_CONFIG_KEYS.state(workspaceId),
    enabled: enabled && Boolean(workspaceId),
    queryFn: fetchWorkspaceConfigState,
    meta: { errorHandled: true },
  });
}

export function usePendingConfigPlans(
  workspaceId: string | null,
  enabled = true,
) {
  return useQuery<ConfigPlanList>({
    queryKey: WORKSPACE_CONFIG_KEYS.pendingPlans(workspaceId),
    enabled: enabled && Boolean(workspaceId),
    queryFn: () => fetchConfigPlans({ status: "pending", limit: 20 }),
    meta: { errorHandled: true },
  });
}

export function useAppliedConfigPlans(
  workspaceId: string | null,
  enabled = true,
) {
  return useQuery<ConfigPlanList>({
    queryKey: WORKSPACE_CONFIG_KEYS.appliedPlans(workspaceId),
    enabled: enabled && Boolean(workspaceId),
    queryFn: () => fetchConfigPlans({ applied: true, limit: 20 }),
    meta: { errorHandled: true },
  });
}

export function useConfigPlanDetail(
  workspaceId: string | null,
  ref: string | null,
  enabled = true,
) {
  return useQuery<ConfigPlan>({
    queryKey: WORKSPACE_CONFIG_KEYS.planDetail(workspaceId, ref),
    enabled: enabled && Boolean(workspaceId) && Boolean(ref),
    queryFn: () => fetchConfigPlanDetail(ref as string),
    retry: false,
    meta: { errorHandled: true },
  });
}

export function useApplyConfigPlan() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      ref,
      acknowledgeIrreversible,
    }: {
      ref: string;
      acknowledgeIrreversible: boolean;
    }) =>
      applyConfigPlan(ref, {
        acknowledge_irreversible: acknowledgeIrreversible,
      }),
    meta: { errorHandled: true },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: WORKSPACE_CONFIG_KEYS.all });
    },
  });
}

export function useCreatePromotePlan() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (sourceWorkspaceId: string) =>
      createPromotePlan(sourceWorkspaceId),
    meta: { errorHandled: true },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: WORKSPACE_CONFIG_KEYS.all });
    },
  });
}

export function useCreateRollbackPlan() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (ref: string) => createRollbackPlan(ref),
    meta: { errorHandled: true },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: WORKSPACE_CONFIG_KEYS.all });
    },
  });
}
