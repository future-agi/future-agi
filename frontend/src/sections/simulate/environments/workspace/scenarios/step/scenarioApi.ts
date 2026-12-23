import type { UseMutationResult, UseQueryResult } from "@tanstack/react-query";
import {
  useArchiveScenario as useArchiveScenarioJs,
  useBulkArchiveScenarios as useBulkArchiveScenariosJs,
  useHarnessScenarios as useHarnessScenariosJs,
  useValidateScenarios as useValidateScenariosJs,
} from "src/api/simulate-environments/scenariosHooks";
import { resolveScenarioSelection as resolveScenarioSelectionJs } from "src/api/simulate-environments/scenarioSelection";
import { useChangeScenarioTags as useChangeScenarioTagsJs } from "src/api/simulate-environments/scenarioTags";
import type { HarnessScenarioValidateResponseApi } from "src/generated/api-contracts/api.schemas";
import type {
  ScenarioLifecycle,
  ScenarioRow,
  ServedScenarioRow,
} from "./scenariosStep.types";

// The JS scenario hooks and reader, typed here for what the Scenarios tab passes them.

export const useValidateScenarios = useValidateScenariosJs as unknown as (
  envId: string,
) => UseMutationResult<
  HarnessScenarioValidateResponseApi | undefined,
  unknown,
  { keys?: string[] }
>;

export const useArchiveScenario = useArchiveScenarioJs as unknown as (
  envId: string,
) => UseMutationResult<
  { live?: boolean; lifecycle?: ScenarioLifecycle } | undefined,
  unknown,
  { key: string; restore: boolean }
>;

export const useBulkArchiveScenarios = useBulkArchiveScenariosJs as unknown as (
  envId: string,
) => UseMutationResult<
  { archived: unknown[]; skipped: unknown[] },
  unknown,
  { scenarioKeys: string[] }
>;

export const useChangeScenarioTags = useChangeScenarioTagsJs as unknown as (
  envId: string,
) => UseMutationResult<
  unknown,
  unknown,
  { scenarioKeys: string[]; add: string[]; remove: string[] }
>;

export const useHarnessScenarios = useHarnessScenariosJs as unknown as (args: {
  jobId: string | null;
  search: string;
  pageSize: number;
}) => UseQueryResult<{ rows: ScenarioRow[] }>;

export const resolveScenarioSelection =
  resolveScenarioSelectionJs as unknown as <Picked>(
    envId: string,
    options: {
      search?: string;
      filters: Record<string, string | string[]>;
      mode: string;
      marked?: string[];
      pick: (row: ServedScenarioRow) => Picked;
    },
  ) => Promise<Picked[]>;
