import type { UseMutationResult } from "@tanstack/react-query";
import type {
  HarnessLifecycleCountsApi,
  HarnessScenarioAmendResponseApi,
  HarnessScenarioEditingApi,
  HarnessScenarioRowApi,
} from "src/generated/api-contracts/api.schemas";
import type { ScenarioQualityReview } from "src/api/simulate-environments/scenarioQualityReview";
import type useSelection from "../useSelection";
import type { MustPassSummaryData } from "../MustPassProtectionBar";
import type { ScenarioBatch } from "../scenarioBatchUtils";

// The slice of the workspace environment this tab reads.
export interface ScenarioEnv {
  id: string;
  versioning?: { enabled?: boolean } | null;
  benchmarkRelease?: { isLocked?: boolean; repeats?: number } | null;
  composition?: { composition_id?: string; partner_count?: number } | null;
  designBuild?: unknown;
  supportsEvidenceImports?: boolean;
  worldSurface?: object | null;
}

export interface ScenarioLifecycle {
  state?: string;
  must_pass?: boolean;
  reason?: string | null;
}

// A row as scenarioFromApi maps it, as far as these parts read it.
export interface ScenarioRow {
  id: string;
  scenarioKey: string;
  name: string;
  title?: string;
  useCase?: string | null;
  situation?: string | null;
  expected?: string | null;
  critical?: boolean;
  lifecycle?: ScenarioLifecycle | null;
  qualityReview?: ScenarioQualityReview | null;
  batch?: ScenarioBatch | null;
}

// A page of rows as useScenarioPage answers it, as far as these parts read it.
export interface ScenarioPage {
  rows: ScenarioRow[];
  total: number;
  loading: boolean;
  switching: boolean;
  pageIds: string[];
  pageGroups: { id: string; totalInGroup?: number }[];
  levelLabels: Record<string, string>;
  privateFields: string[];
  scenarioEditing: HarnessScenarioEditingApi | null;
  proofCounts:
    | (Partial<HarnessLifecycleCountsApi> & { must_pass?: number })
    | null;
  mustPassSummary: MustPassSummaryData | null;
}

export type ScenarioSelection = ReturnType<typeof useSelection>;

// A row as the list route serves it, which is what a selection is resolved from.
export type ServedScenarioRow = Omit<HarnessScenarioRowApi, "draft_change"> & {
  draft_change?: string | null;
};

// Projects every selected row, read under the current search and filters.
export type ResolveSelection = <Picked>(
  pick: (row: ServedScenarioRow) => Picked,
) => Promise<Picked[]>;

export type AmendResponse = Partial<HarnessScenarioAmendResponseApi>;

export interface AmendBody {
  rework: boolean;
  changes: {
    op: string;
    scenario?: string;
    scenarios?: string[];
    field?: string;
    value?: unknown;
  }[];
}

// One change at a time: every part that edits scenarios shares this mutation, so each knows when another is saving.
export type AmendScenarios = UseMutationResult<
  AmendResponse | undefined,
  unknown,
  AmendBody
>;

// The running-validation answer; its fields are null while none runs.
export interface RunningValidation {
  job_id?: string | null;
  scenario_keys?: string[] | null;
  to_prove?: number | null;
}

export interface PendingDelete {
  count: number;
  // Yields the names to drop.
  resolve: () => Promise<string[]>;
}

export interface PendingBulkAction {
  title: string;
  description: string;
  confirmLabel: string;
  confirmColor?: "primary" | "error";
  command: string;
  run: () => Promise<void>;
}

// Keys are undefined to run every scenario but `exclude`.
export type StartRun = (
  keys: string[] | undefined,
  trials: number,
  options?: { exclude?: string[] },
) => void;
