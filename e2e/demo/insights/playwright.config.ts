import { defineConfig } from '@playwright/test';
import { E2E } from '../../lib/env';

// Run against the isolated, licensed E2E stack. Recording starts inside the
// signed-in product. The login and setup are excluded from the film.
export default defineConfig({
  testDir: '.',
  projects: [
    ...(process.env.E2E_CHANGE_JOURNEY === '1'
      ? [
          { name: 'journey', testMatch: 'change-journey.spec.ts' },
          { name: 'observe-why', testMatch: 'observe-why.spec.ts' },
        ]
      : []),
    ...(process.env.E2E_INSIGHTS_LIVE === '1'
      ? [
          { name: 'live', testMatch: 'live-topics.spec.ts' },
          { name: 'topic-why', testMatch: 'topic-why.spec.ts' },
        ]
      : []),
    { name: 'walkthrough', testMatch: 'support-journey.spec.ts' },
    { name: 'explore', testMatch: 'explore-responsive.spec.ts' },
    ...(process.env.E2E_INSIGHTS_FILTER === '1'
      ? [{ name: 'filter', testMatch: 'session-filter.spec.ts' }]
      : []),
  ],
  retries: 0,
  workers: 1,
  timeout: 300_000,
  expect: { timeout: 45_000 },
  reporter: 'list',
  use: {
    baseURL: E2E.appUrl,
    viewport: { width: 1500, height: 980 },
    deviceScaleFactor: 1,
    screenshot: 'only-on-failure',
    trace: 'off',
    video: 'off',
    contextOptions: { reducedMotion: 'reduce' },
  },
});
