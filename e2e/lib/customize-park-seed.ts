import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { zipSync } from 'fflate';
import { resolveBackendContainer, runSeedScript, seedSuffix } from './simulate-seed';

export interface ParkedCustomizationSeed {
  jobId: string;
  questionId: string;
  attemptId: string;
  prompt: string;
}

export interface DesignProposalSeed {
  jobId: string;
  attemptId: string;
  messageId: string;
  firstTool: string;
  lastTool: string;
  promptLength: number;
  payloadBytes: number;
}

const SEED_PY = fileURLToPath(new URL('./customize_park_seed.py', import.meta.url));
const GOLDEN_PROPOSE_DESIGN = fileURLToPath(
  new URL('../../futureagi/simulate/tests/fixtures/alk_propose_design_event.v1.json', import.meta.url),
);

function runPackedSeed<T>(operation: string, env: Record<string, string>): T {
  const container = resolveBackendContainer();
  const suffix = env.SEED_SUFFIX ?? seedSuffix();
  const name = `customize-park-${operation}-${suffix}.py`;
  const dir = mkdtempSync(join(tmpdir(), 'e2e-customize-park-'));
  try {
    const zipPath = join(dir, name);
    writeFileSync(
      zipPath,
      zipSync(
        {
          '__main__.py': readFileSync(SEED_PY),
          'alk_propose_design_event.v1.json': readFileSync(GOLDEN_PROPOSE_DESIGN),
        },
        { level: 0 },
      ),
    );
    return runSeedScript(container, zipPath, name, {
      SEED_OPERATION: operation,
      SEED_SUFFIX: suffix,
      ...env,
    }) as T;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

/** Seed a parked customization copy whose paused sandbox attempt still has cleanup_verified_at = NULL. */
export function seedParkedCustomization(opts: {
  organizationId: string;
  workspaceId: string;
  prompt?: string;
}): ParkedCustomizationSeed {
  const suffix = seedSuffix();
  return runPackedSeed<ParkedCustomizationSeed>('park', {
    SEED_ORG_ID: opts.organizationId,
    SEED_WORKSPACE_ID: opts.workspaceId,
    SEED_SUFFIX: suffix,
    ...(opts.prompt ? { SEED_PROMPT: opts.prompt } : {}),
  });
}

/** Mark the parked customization attempt's cleanup_verified_at so Continue can proceed. */
export function markCustomizationAttemptCleaned(opts: { attemptId: string }): {
  attemptId: string;
  cleanupVerified: boolean;
} {
  return runPackedSeed('cleanup_verified', { SEED_ATTEMPT_ID: opts.attemptId });
}

/** Re-emit the same question_requested message_id after Continue, standing in for ALK re-asking. */
export function reemitCustomizationQuestion(opts: {
  jobId: string;
  questionId: string;
  prompt: string;
}): { jobId: string; questionId: string } {
  return runPackedSeed('reemit_question', {
    SEED_JOB_ID: opts.jobId,
    SEED_QUESTION_ID: opts.questionId,
    SEED_PROMPT: opts.prompt,
  });
}

/** Seed a scratch design job with the golden >16 KiB / >1k-char ALK propose_design card. */
export function seedDesignProposal(opts: {
  organizationId: string;
  workspaceId: string;
}): DesignProposalSeed {
  const suffix = seedSuffix();
  return runPackedSeed<DesignProposalSeed>('design', {
    SEED_ORG_ID: opts.organizationId,
    SEED_WORKSPACE_ID: opts.workspaceId,
    SEED_SUFFIX: suffix,
  });
}

/** End a seeded design job with failure.code='design_unfinished' through the service cleanup path. */
export function failDesignUnfinished(opts: { attemptId: string }): {
  jobId: string;
  state: string;
  failure: { code: string; message: string } | null;
} {
  return runPackedSeed('fail_design', { SEED_ATTEMPT_ID: opts.attemptId });
}
