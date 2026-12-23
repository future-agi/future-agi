import type { ComponentProps } from "react";
import type { CreditExhaustionBanner } from "src/components/CreditExhaustionBanner";
import type BuildSourceFields from "../shared/BuildSourceFields";

export interface PreflightCheck {
  id?: string;
  status?: string;
  label?: string;
  detail?: string;
  fix?: string;
  reason_code?: string;
  evidence?: unknown[];
  missing?: string[];
  candidates?: string[];
}

export interface CredentialProbe {
  ok?: boolean;
  rejected?: boolean;
  provider?: string;
  label?: string;
  message?: string;
  aliases?: string[];
}

interface CredentialRequirement {
  environment_name: string;
  purpose?: string;
  required?: boolean;
  status?: string;
  kind?: string;
}

export interface CredentialChoice {
  id?: string;
  purpose?: string;
  satisfied?: boolean;
  options?: string[][];
}

export interface PreflightResult {
  ready_to_submit?: boolean;
  elapsed_ms?: number;
  source?: { candidates?: string[] };
  checks?: PreflightCheck[];
  credentials?: {
    scanned_files?: number;
    detected_connectors?: string[];
    requirements?: CredentialRequirement[];
    credential_choices?: CredentialChoice[];
    probe?: CredentialProbe[];
  };
}

/** The parts of a build the preflight row reads. */
export interface PreflightBuild {
  status: string;
  result?: PreflightResult | null;
  error?: unknown;
  readyToSubmit?: boolean;
}

/** The parts of a build the parallel worlds row reads and changes. */
export interface ParallelBuild {
  parallelismEnabled?: boolean | null;
  parallelism: number;
  parallelismInput?: string;
  admittedParallelism?: number;
  setParallelism: (value: string) => void;
}

type CreditBanner = ComponentProps<typeof CreditExhaustionBanner>;

/** What usePanelBuild gives a setup form. */
export interface FormBuild extends PreflightBuild, ParallelBuild {
  canCommit?: boolean;
  committing: boolean;
  commitBuild: () => void;
  sources?: ComponentProps<typeof BuildSourceFields>["sources"];
  keys?: { blocked?: boolean; reason?: string | null; unchecked?: string[] };
  valuesToFix?: unknown[];
  agentValuesToFix?: unknown[];
  valuesRefusedAtBuild?: boolean;
  creditExhaustion: Pick<CreditBanner, "error" | "onUpgrade" | "onDismiss">;
}
