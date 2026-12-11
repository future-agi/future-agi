import axios, { endpoints } from "src/utils/axios";
import type {
  ApplyPlanRequestApi,
  ChangeResultApi,
  ConfigPlanListResponseApi,
  ConfigPlanResponseApi,
  ManagedSettingItemApi,
  PlanChangeApi,
  PlanSummaryCountsApi,
  StaleItemApi,
  WorkspaceConfigStateResponseApi,
} from "src/generated/api-contracts/api.schemas";

export type WorkspaceConfigState = WorkspaceConfigStateResponseApi;
export type ManagedSettingItem = ManagedSettingItemApi;
export type ConfigPlan = ConfigPlanResponseApi;
export type ConfigPlanList = ConfigPlanListResponseApi;
export type PlanChange = PlanChangeApi;
export type ChangeResult = ChangeResultApi;
export type PlanSummaryCounts = PlanSummaryCountsApi;
export type StaleItem = StaleItemApi;

export async function fetchWorkspaceConfigState(): Promise<WorkspaceConfigState> {
  const { data } = await axios.get<WorkspaceConfigStateResponseApi>(
    endpoints.workspaceConfig.state,
  );
  return data;
}

export async function fetchConfigPlans(params: {
  applied?: boolean;
  status?: "pending" | "applying" | "applied" | "partially_applied" | "failed";
  limit?: number;
  offset?: number;
}): Promise<ConfigPlanList> {
  const { data } = await axios.get<ConfigPlanListResponseApi>(
    endpoints.workspaceConfig.plans,
    { params },
  );
  return data;
}

export async function fetchConfigPlanDetail(ref: string): Promise<ConfigPlan> {
  const { data } = await axios.get<ConfigPlanResponseApi>(
    endpoints.workspaceConfig.planDetail(ref),
  );
  return data;
}

export async function applyConfigPlan(
  ref: string,
  payload: ApplyPlanRequestApi = { acknowledge_irreversible: false },
): Promise<ConfigPlan> {
  const { data } = await axios.post<ConfigPlanResponseApi>(
    endpoints.workspaceConfig.planApply(ref),
    payload,
  );
  return data;
}

export async function createPromotePlan(
  sourceWorkspaceId: string,
): Promise<ConfigPlan> {
  const { data } = await axios.post<ConfigPlanResponseApi>(
    endpoints.workspaceConfig.plans,
    {
      origin: "promote",
      source_workspace_id: sourceWorkspaceId,
    },
  );
  return data;
}

export async function createRollbackPlan(ref: string): Promise<ConfigPlan> {
  const { data } = await axios.post<ConfigPlanResponseApi>(
    endpoints.workspaceConfig.planRollback(ref),
    {},
  );
  return data;
}
