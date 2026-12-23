import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { resolveBackendContainer, runSeedScript, seedSuffix } from './simulate-seed';

const CERTIFY_OPERATION = {
  COMPLETE_CERTIFIED: 'complete_certified',
  COMPLETE_REJECTED: 'complete_rejected',
} as const;

export interface AutoDispatchedCertificationJob {
  jobId: string;
  baseUrl: string;
}

export interface CompleteEnvHubCertificationOptions {
  submissionId?: string;
  ref?: string;
  waitSeconds?: number;
  releaseName?: string;
  runSuffix?: string;
  queuedVersionId?: string;
}

export interface CompleteEnvHubCertificationResult {
  versionId: string;
  jobId: string;
  certificationStatus: string;
  reviewStatus: string;
  environmentDigest: string;
  suiteDigest: string;
  publicSuiteDigest: string;
  environmentReleaseId: string;
  suiteReleaseId: string;
  publicSuiteReleaseId: string;
  contentionStatus?: number;
  contentionCode?: string;
  autoDispatchedJobs?: AutoDispatchedCertificationJob[];
}

export interface RejectEnvHubCertificationOptions {
  submissionId?: string;
  ref?: string;
  waitSeconds?: number;
  rejectedReason: string;
  rejectedFix: string;
}

export interface RejectEnvHubCertificationResult {
  versionId: string;
  jobId: string;
  certificationStatus: string;
  reviewStatus: string;
  outcome: string;
}

function runCertifyScript<T>(env: Record<string, string>, waitSeconds?: number): T {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const directory = mkdtempSync(join(tmpdir(), 'e2e-env-hub-certify-'));
  const scriptName = `env-hub-certify-${suffix}.py`;
  const scriptPath = join(directory, scriptName);
  writeFileSync(
    scriptPath,
    readFileSync(fileURLToPath(new URL('./env_hub_certify.py', import.meta.url))),
  );
  const timeoutMs =
    waitSeconds !== undefined && waitSeconds > 0
      ? Math.max(120_000, Math.ceil(waitSeconds * 1000) + 60_000)
      : undefined;
  try {
    return runSeedScript(container, scriptPath, scriptName, env, timeoutMs) as T;
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
}

function buildSelectorEnv(opts: {
  submissionId?: string;
  ref?: string;
  waitSeconds?: number;
}): Record<string, string> {
  if (!opts.submissionId && !opts.ref) {
    throw new Error('env-hub-certify requires either submissionId or ref.');
  }
  const env: Record<string, string> = {};
  if (opts.submissionId) {
    env.ENV_HUB_SUBMISSION_ID = opts.submissionId;
  }
  if (opts.ref) {
    env.ENV_HUB_REF = opts.ref;
  }
  if (opts.waitSeconds !== undefined) {
    env.ENV_HUB_WAIT_SECONDS = String(opts.waitSeconds);
  }
  return env;
}

/** Completes an Environment Hub submission as certified through `complete_env_hub_job`. */
export function completeEnvHubCertification(
  opts: CompleteEnvHubCertificationOptions,
): CompleteEnvHubCertificationResult {
  const env: Record<string, string> = {
    ENV_HUB_CERTIFY_OPERATION: CERTIFY_OPERATION.COMPLETE_CERTIFIED,
    ...buildSelectorEnv(opts),
  };
  if (opts.releaseName) {
    env.ENV_HUB_RELEASE_NAME = opts.releaseName;
  }
  if (opts.runSuffix) {
    env.ENV_HUB_RUN_SUFFIX = opts.runSuffix;
  }
  if (opts.queuedVersionId) {
    env.ENV_HUB_QUEUED_VERSION_ID = opts.queuedVersionId;
  }
  return runCertifyScript<CompleteEnvHubCertificationResult>(env, opts.waitSeconds);
}

/** Completes an Environment Hub submission as rejected through `complete_env_hub_job`. */
export function rejectEnvHubCertification(
  opts: RejectEnvHubCertificationOptions,
): RejectEnvHubCertificationResult {
  const env: Record<string, string> = {
    ENV_HUB_CERTIFY_OPERATION: CERTIFY_OPERATION.COMPLETE_REJECTED,
    ENV_HUB_REJECTED_REASON: opts.rejectedReason,
    ENV_HUB_REJECTED_FIX: opts.rejectedFix,
    ...buildSelectorEnv(opts),
  };
  return runCertifyScript<RejectEnvHubCertificationResult>(env, opts.waitSeconds);
}
