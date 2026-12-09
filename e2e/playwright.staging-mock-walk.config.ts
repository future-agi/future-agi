// The staging mock connectors' walk (walks/staging-mock/README.md): one worker, one
// browser, outside the main suite. Run only on a Standalone stack started with the
// walk overlay.
import { defineConfig } from '@playwright/test';
import { E2E } from './lib/env';

export default defineConfig({
  testDir: 'walks/staging-mock',
  testMatch: [process.env.WALK_SPEC ?? 'staging-mock-walk.spec.ts'],
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 540_000,
  expect: { timeout: 10_000 },
  reporter: [['list']],
  outputDir: process.env.WALK_OUTPUT_DIR ?? 'staging-mock-walk-results',
  use: { baseURL: E2E.appUrl, trace: 'off', screenshot: 'off', video: 'off' },
});
