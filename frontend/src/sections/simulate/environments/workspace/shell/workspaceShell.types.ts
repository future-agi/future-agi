import type { UseQueryResult } from "@tanstack/react-query";

import type { useWorkspaceChat } from "src/api/simulate-environments/workspaceChat";
import type {
  HarnessDesignRequestApi,
  HarnessJobInfoApi,
  HarnessJobReadApi,
} from "src/generated/api-contracts/api.schemas";

export type WorkspaceChat = ReturnType<typeof useWorkspaceChat>;

/** What these files read of the environment record useEnvironment builds. */
export interface WorkspaceEnv {
  id: string;
  name?: string;
  status?: string;
  buildStatus?: string;
  // What the header says while a build or a review is under way.
  buildingLabel?: string;
  buildingTooltip?: string;
  awaitingApproval?: boolean;
  beforeDesignApproval?: boolean;
  designApproved?: boolean;
  // Present on an environment bound to an agent.
  composition?: object;
  endConditions?: {
    max_duration_seconds?: number | null;
    max_turns?: number | null;
  } | null;
  versioning?: { enabled?: boolean; nudges_enabled?: boolean } | null;
  testSubject?: { id?: string | null } | null;
  // Present on a locked public benchmark release.
  benchmarkRelease?: { isLocked?: boolean; repeats?: number | null } | null;
}

// Older client state holds only the evaluation's id.
export type AppliedEvaluation = string | { id?: string; name?: string };

/** What these files read of the environment's client state. */
export interface WorkspaceEnvState {
  scenarios?: object[];
  evals?: AppliedEvaluation[];
  runs?: object[];
}

export type WorkspaceDesign = Partial<
  Pick<
    HarnessDesignRequestApi,
    "requirements" | "modality" | "personal_data_mode"
  >
> & {
  // The job this design continues.
  resume_from?: string | null;
};

export interface ReviewSource {
  key: string;
  name: string;
  kind?: string;
  purpose?: string;
}

/** The files a design review reads, with the review they came in. */
export interface ReviewedSources {
  reviewId?: string | null;
  items: ReviewSource[];
}

export interface JobSourceReview {
  id?: string;
  state?: string;
  applying?: boolean;
}

/** The job metadata these files read; the contract types it only as a map. */
export interface WorkspaceJobMetadata {
  source_review?: JobSourceReview | null;
  source_review_id?: string | null;
  design_review?: { status?: string; approved_at?: string | null } | null;
  review_sources?: ReviewSource[] | null;
  design?: WorkspaceDesign | null;
  design_result?: { suite?: { id?: string } | null } | null;
  customization?: unknown;
  adaptation?: { mode?: string } | null;
  adaptation_result?: { composition_id?: string } | null;
  agent_definition_id?: string | null;
  agent_version_id?: string | null;
  agent_check_hold?: { version_label?: string } | null;
}

export type WorkspaceJob = Omit<HarnessJobReadApi, "job"> & {
  job: Omit<HarnessJobInfoApi, "metadata"> & {
    metadata?: WorkspaceJobMetadata | null;
  };
};

export type WorkspaceJobQuery = Pick<
  UseQueryResult<WorkspaceJob>,
  "data" | "error" | "refetch"
>;

/** A step of a build, as buildSteps lists them. */
export interface BuildStep {
  no: number;
  label: string;
  phase?: string;
  stage?: string;
  design?: boolean;
  // The stage a build ended at while it was held before its first step.
  held?: string;
}

/** What each tab waits for while a build runs, by tab id. */
export type TabWaits = Record<
  string,
  {
    phase: string;
    now?: boolean;
    stopped?: boolean;
    step?: string;
    held?: boolean;
    reason?: string | null;
  }
>;
