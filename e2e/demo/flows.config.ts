import { defineConfig } from '@playwright/test';

// The product flows (demo/run.sh <flow>). The Skills walkthrough keeps playwright.demo.config.ts.
export default defineConfig({
  testDir: './flows',
  testMatch: ['**/*.flow.ts'],
  workers: 1,
  retries: 0,
  timeout: 3_600_000,
  reporter: [['list']],
  outputDir: '../test-results/demo-flows',
});
