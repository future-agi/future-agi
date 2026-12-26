import path from "node:path";
import process from "node:process";
import { defineConfig } from "vitest/config";
import { BaseSequencer } from "vitest/node";
import { mergeConfig } from "vite";
import viteConfig from "./vite.config.js";
import {
  partition,
  readDurations,
  SPLIT_BY,
} from "./scripts/ci-vitest-shards.mjs";

// `--shard` splits by the recorded file times in .vitest-durations.json, so
// the CI shards finish together; without that file, by count as Vitest does.
class DurationSequencer extends BaseSequencer {
  async shard(files) {
    const recorded = readDurations();
    globalThis[SPLIT_BY] = recorded?.digest ?? null;
    if (!recorded) return super.shard(files);
    const { root, shard } = this.ctx.config;
    const names = files.map((spec) => path.relative(root, spec.moduleId));
    const owner = partition(names, recorded.times, shard.count);
    return files.filter((_, at) => owner[at] === shard.index);
  }
}

export default mergeConfig(
  viteConfig,
  defineConfig({
    resolve: {
      dedupe: ["react-router", "react-router-dom"],
      alias: [
        {
          find: /^react-router$/,
          replacement: path.resolve(
            process.cwd(),
            "node_modules/react-router/dist/development/index.mjs",
          ),
        },
        {
          find: /^react-router-dom$/,
          replacement: path.resolve(
            process.cwd(),
            "node_modules/react-router-dom/dist/index.mjs",
          ),
        },
      ],
    },
    // Tests supply their environment explicitly; never load developer dotenv files.
    envDir: false,
    // Source tests may opt into census holds without changing launch/backend mode.
    define: { __DSX_CENSUS_B_TEST_BUILD__: "true" },
    test: {
      globals: true,
      environment: "jsdom",
      setupFiles: ["./src/setupTests.js"],
      css: true,
      // Performance optimizations
      cache: true,
      sequence: { sequencer: DurationSequencer },
      maxConcurrency: 4,
      maxWorkers: "50%",
      minWorkers: 1,
      testTimeout: 30000,
      hookTimeout: 30000,
      // Coverage configuration
      coverage: {
        provider: "v8",
        reporter: ["text", "json", "html", "lcov"],
        exclude: [
          "node_modules/",
          "src/setupTests.js",
          "src/utils/test-utils.jsx",
          "**/*.test.{js,jsx,ts,tsx}",
          "**/*.stories.{js,jsx,ts,tsx}",
          "src/main.jsx",
          "dist/",
          "build/",
          ".storybook/",
          // offlineIconPlugin's virtual modules ("\0virtual:offline-icons/...")
          // are not files; the html reporter cannot write a page for them.
          "**/*virtual:offline-icons/**",
        ],
        thresholds: {
          global: {
            branches: 70,
            functions: 70,
            lines: 70,
            statements: 70,
          },
        },
      },
      // Include patterns for different test types
      include: [
        "src/**/*.{test,spec}.{js,jsx,ts,tsx}",
        "src/__tests__/**/*.{js,jsx,ts,tsx}",
        // api-journey UNIT tests only (*.test.*). The *.spec.js files under
        // api-journeys are Playwright specs (import @playwright/test) and must
        // NOT be collected by vitest.
        "scripts/api-journeys/**/*.test.{js,mjs}",
      ],
      // Exclude patterns
      exclude: ["node_modules/", "dist/", "build/", ".storybook/"],
    },
  }),
);
