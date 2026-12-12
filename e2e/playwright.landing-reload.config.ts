// AUTH-E2E-022b (flows/auth/landing-reload-recovery.spec.ts) on the landing
// config: the walk browser projects, one worker, the count-only reporter.
import { defineConfig } from '@playwright/test';
import landing from './playwright.landing.config';

const out = process.env.E2E_LANDING_OUT ?? 'landing-reload-results';

export default defineConfig({
  ...landing,
  testMatch: ['flows/auth/landing-reload-recovery.spec.ts'],
  outputDir: `${out}/artifacts`,
  reporter: [['list'], ['./walks/vm/counts-reporter.cjs', { outputFile: `${out}/counts.json` }]],
});
