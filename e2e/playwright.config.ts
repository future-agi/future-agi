import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { defineConfig } from '@playwright/test';
import { E2E } from './lib/env';
import { grepInvertPattern } from './lib/quarantine';
import { withValueFreeReporter, withValueFreeUse } from './lib/value-free';

const quarantine = grepInvertPattern();
const experimentsSerial = /@experiments-serial/;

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
  testMatch: ['flows/**/*.spec.ts', 'harness/**/*.spec.ts'],
  // J02.L2 is a DRAFT_UNREVIEWED / NOT_RUN source draft with no adapter: every case
  // fails closed by design, so it is not a catalog flow (no @flow) and stays out of
  // this suite and playwright.compat.config.ts (which spreads this config) until its
  // own config (like playwright.j07.config.ts for J07) binds an admitted adapter
  // through project.metadata['J02.L2'].
  testIgnore: ['flows/auth/j02-l2-console-context-rebind.spec.ts'],
  // Scrub every trace archive left in the output directory, audit it
  // with the independent detector and fail the run on any finding (lib/trace-hygiene/).
  globalTeardown: './lib/trace-hygiene/global-teardown.ts',
  grepInvert: quarantine,
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  // CI re-runs a failed test once; the report job lists the tests that passed
  // on retry (scripts/shard-report.mjs). Live-provider flows never retry, and
  // the paid or receipt-checked suites pass --retries=0 themselves.
  retries: process.env.CI && !process.env.E2E_LIVE_LLM ? 1 : 0,
  // Local runs 3 workers; CI scales via ciWorkers() (Standalone 3, Distributed 2, or E2E_PW_WORKERS).
  workers: process.env.CI ? ciWorkers() : 3,
  // Covers ordinary flows; a flow waiting on a longer POLL budget (e.g. CDC_VISIBLE, 180s) raises its own limit via test.setTimeout.
  timeout: 120_000,
  expect: { timeout: 10_000 },
  // E2E_VALUE_FREE=1 puts lib/value-free-reporter.ts first (HR-JRN-01); unset, this exact list.
  reporter: withValueFreeReporter(process.env.CI
    ? [['blob'], ['github'], ['html', { open: 'never' }]]
    : [['list'], ['html', { open: 'never' }]]),
  // E2E_VALUE_FREE=1 turns trace, screenshot and video off (HR-JRN-01); unset, these exact options.
  use: withValueFreeUse({
    baseURL: E2E.appUrl,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    video: process.env.E2E_RECORD_VIDEO === '1' ? 'on' : 'off',
  }),
  projects: [
    {
      name: 'parallel',
      // Project grepInvert replaces the inherited value, so retain every quarantine.
      grepInvert: quarantine ? [quarantine, experimentsSerial] : experimentsSerial,
    },
    {
      name: 'experiments-serial',
      grep: experimentsSerial,
      fullyParallel: false,
      // File-level sequencing alone does not prevent different specs overlapping.
      workers: 1,
    },
  ],
});
