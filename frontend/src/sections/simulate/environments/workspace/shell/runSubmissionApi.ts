export type {
  SubmissionScope,
  UnconfirmedSubmission,
} from "../run/unconfirmedSubmissionStore";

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
