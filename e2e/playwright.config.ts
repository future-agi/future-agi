import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { defineConfig } from '@playwright/test';
import { E2E } from './lib/env';
import { grepInvertPattern } from './lib/quarantine';
import { SPEC_GLOBS, errorFeedLegSpecs, listEntitledErrorFeedSpecs, parseShard, shardTestMatch } from './lib/shard';

// E2E_SHARD=k/N (CI sets it per matrix leg) runs one duration-balanced share of
// the spec files; see lib/shard.ts. Each shard's blob report needs its own file
// name, because the report job merges all of them from one directory.
const shard = parseShard(process.env.E2E_SHARD);
const blobName = shard ? `report-${shard.index}-of-${shard.total}.zip` : 'report.zip';

// SKILLS_COHORT=ordinary (CI's ordinary legs and their report job) runs the exact
// complement of the cases the Skills cohorts own, so the shard parity proof lists
// what those legs ran. Cohort jobs set their own name and select their cases with
// --grep; the flow catalog and local runs leave it unset and see every test.
function ordinaryGrep(): RegExp | undefined {
  if (process.env.SKILLS_COHORT !== 'ordinary') return undefined;
  const script = fileURLToPath(new URL('./scripts/skills-coverage.py', import.meta.url));
  const run = spawnSync('python3', ['-I', script, 'ordinary'], { encoding: 'utf8' });
  const pattern = run.stdout?.trim();
  if (run.status !== 0 || !pattern) throw new Error(`skills-coverage.py ordinary failed (${run.status}): ${run.stderr}`);
  return new RegExp(pattern);
}

// These specs need the entitled Error Feed stack (E2E_STACK=error-feed bin/e2e);
// other stacks leave them out of the listing instead of skipping them at run time.
// CI splits them into legs (E2E_ERROR_FEED_LEG=k/N); only the run selection
// narrows, so every other stack still leaves all of them out.
const ERROR_FEED_STACK_ONLY = listEntitledErrorFeedSpecs();

// The cohort fixture takes its own masked screenshot; don't also record an unmasked one.
const skillsCapture = Boolean(process.env.SKILLS_FAILURE_SCREENSHOT_DIR);

// CI worker concurrency: Standalone runs 2 Granian workers + a separate
// Temporal worker on a 4-vCPU/16-GiB runner (~3-4 GiB stack RSS); Distributed
// defaults to 2 until RSS-profiled. Override with E2E_PW_WORKERS.
function ciWorkers(): number {
  const raw = process.env.E2E_PW_WORKERS?.trim();
  if (raw) {
    const parsed = Number(raw);
    if (!Number.isInteger(parsed) || parsed < 1) {
      throw new Error(`E2E_PW_WORKERS must be a positive integer, got "${raw}"`);
    }
    return parsed;
  }
  return process.env.E2E_STACK === 'standalone' ? 3 : 2;
}

export default defineConfig({
  testDir: '.',
  globalSetup: process.env.SKILLS_CAMPAIGN_PREFLIGHT === '1' ? './stack/check-skills-capabilities.ts' : undefined,
  testMatch: process.env.E2E_ERROR_FEED_ONLY === '1'
    ? errorFeedLegSpecs() : shardTestMatch() ?? SPEC_GLOBS,
  testIgnore: [
    // Native flows require their separate, fail-closed cloud qualification setup.
    '**/*.native.spec.ts',
    ...(process.env.E2E_STACK === 'error-feed' || process.env.E2E_INCLUDE_ERROR_FEED_STACK
      ? [] : ERROR_FEED_STACK_ONLY),
  ],
  grep: ordinaryGrep(),
  grepInvert: grepInvertPattern(),
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  // CI re-runs a failed test once; the report job lists the tests that passed
  // on retry (scripts/shard-report.mjs). Live-provider flows never retry, and
  // the paid or receipt-checked suites pass --retries=0 themselves.
  retries: process.env.CI && !process.env.E2E_LIVE_LLM ? 1 : 0,
  // Local runs 3 workers; CI scales via ciWorkers() (Standalone 3, Distributed 2, or E2E_PW_WORKERS).
  workers: process.env.CI ? ciWorkers() : 3,
  // Covers ordinary flows; a flow waiting on a longer POLL budget (e.g. EVAL_RESULT, 90s, more than once) raises its own limit via test.setTimeout.
  timeout: 120_000,
  expect: { timeout: 10_000 },
  reporter: process.env.CI
    ? [['blob', { fileName: blobName }], ['github'], ['html', { open: 'never' }]]
    : [['list'], ['html', { open: 'never' }]],
  use: {
    baseURL: E2E.appUrl,
    trace: skillsCapture ? 'off' : 'retain-on-failure',
    screenshot: skillsCapture ? 'off' : 'only-on-failure',
    video: !skillsCapture && process.env.E2E_RECORD_VIDEO === '1' ? 'on' : 'off',
  },
});
