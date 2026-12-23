import { runHarnessEnvironment as runHarnessEnvironmentJs } from "src/api/simulate-environments/harnessEnvironments";
import type { HarnessRunSubmitResponseApi } from "src/generated/api-contracts/api.schemas";

import {
  clearSubmissionInFlight as clearSubmissionInFlightJs,
  clearUnconfirmedSubmission as clearUnconfirmedSubmissionJs,
  isSubmissionInFlight as isSubmissionInFlightJs,
  markSubmissionInFlight as markSubmissionInFlightJs,
  readUnconfirmedSubmission as readUnconfirmedSubmissionJs,
  writeUnconfirmedSubmission as writeUnconfirmedSubmissionJs,
} from "../run/unconfirmedSubmissionStore";
import type { captureUnconfirmedSubmissionScope } from "../run/unconfirmedSubmissionStore";

// The JS run request and submission store, typed here: their `= null` defaults read as the type `null` from
// TypeScript.

export type SubmissionScope = ReturnType<
  typeof captureUnconfirmedSubmissionScope
>;

export interface UnconfirmedSubmission {
  code: string;
  idempotencyKey: string | null;
}

// The piece ("agent", "environment", "suite") to the version id it runs on.
export type VersionPicks = Record<string, string | null | undefined>;

export interface RunRequest {
  ids?: string[];
  exclude?: string[];
  trials?: number;
  picks?: VersionPicks;
  seed?: string | null;
  split?: string | null;
  maxCredits?: number | string | null;
  rerun?: { sourceRunId: string; only: string } | null;
}

export const runHarnessEnvironment = runHarnessEnvironmentJs as unknown as (
  envId: string,
  scenarioIds: string[] | undefined,
  trials: number,
  idempotencyKey: string,
  picks: RunRequest["picks"],
  seed: RunRequest["seed"],
  split: RunRequest["split"],
  excludeIds: string[] | undefined,
  maxCredits: RunRequest["maxCredits"],
  rerun: RunRequest["rerun"],
) => Promise<HarnessRunSubmitResponseApi>;

export const readUnconfirmedSubmission =
  readUnconfirmedSubmissionJs as unknown as (
    envId: string,
    scope: SubmissionScope,
  ) => UnconfirmedSubmission | null;

export const writeUnconfirmedSubmission =
  writeUnconfirmedSubmissionJs as unknown as (
    envId: string,
    submission: UnconfirmedSubmission,
    scope: SubmissionScope,
  ) => void;

export const clearUnconfirmedSubmission =
  clearUnconfirmedSubmissionJs as unknown as (
    envId: string,
    scope: SubmissionScope,
    options: { expectedKey: string },
  ) => boolean;

export const isSubmissionInFlight = isSubmissionInFlightJs as unknown as (
  envId: string,
  scope: SubmissionScope,
) => boolean;

export const markSubmissionInFlight = markSubmissionInFlightJs as unknown as (
  envId: string,
  token: symbol,
  scope: SubmissionScope,
) => void;

export const clearSubmissionInFlight = clearSubmissionInFlightJs as unknown as (
  envId: string,
  token: symbol,
  scope: SubmissionScope,
) => void;
