import {
  useRunPlan as useRunPlanJs,
  useSuiteMembersPage as useSuiteMembersPageJs,
} from "src/api/simulate-environments/versions";
import { useReadiness as useReadinessJs } from "src/api/simulate-environments/readiness";
import type { Split, VersionPicks } from "./runDialog.types";

// These reads are JavaScript, and an option's `= null` default reads as the type `null` from here.

export const useRunPlan = useRunPlanJs as unknown as (
  envId: string | undefined,
  picks: VersionPicks,
  options: {
    enabled?: boolean;
    scenarioKeys?: string[] | null;
    excludeKeys?: string[] | null;
    split?: Split | null;
    trials?: number | null;
    keepPrevious?: boolean;
  },
) => ReturnType<typeof useRunPlanJs>;

export const useSuiteMembersPage = useSuiteMembersPageJs as unknown as (
  envId: string | undefined,
  suiteId: string | null,
  options: {
    search?: string;
    split?: Split | null;
    picks?: VersionPicks;
    enabled?: boolean;
  },
) => ReturnType<typeof useSuiteMembersPageJs>;

export const useReadiness = useReadinessJs as unknown as (
  envId: string | undefined,
  picks: VersionPicks,
  options: {
    keys?: string[] | null;
    exclude?: string[] | null;
    trials?: number;
    enabled?: boolean;
    keepPrevious?: boolean;
  },
) => ReturnType<typeof useReadinessJs>;
