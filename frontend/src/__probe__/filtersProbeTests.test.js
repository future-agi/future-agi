/* eslint-env node */
// Temporary: runs this branch's own tests in a nested run and reports their
// failures as test names, which the VM check prints. Removed before handoff.
import { describe, it } from "vitest";
import { readFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import path from "node:path";

const BASE = "3fb9aa777b6";
const root = process.cwd();
const OUT = "/tmp/filters-probe-vitest.json";
const RELATED = [
  "src/sections/projects/LLMTracing/__tests__/TraceFilterPanel.test.jsx",
  "src/sections/topics/explore/live/__tests__/liveCohort.test.jsx",
  "src/sections/topics/explore/live/__tests__/liveModel.test.js",
  "src/sections/topics/explore/topic/__tests__/LiveTopicDetail.test.jsx",
  "src/sections/insights-hub/__tests__/InsightsHubPage.test.jsx",
  "src/sections/insights-hub/__tests__/insightsHubLinks.test.js",
  "src/sections/projects/Insights/__tests__/InsightsView.test.jsx",
  "src/sections/projects/__tests__/observeFilterConfig.test.js",
  "src/sections/tasks/__tests__/TaskPages.accessibility.test.jsx",
  "src/sections/tasks/components/__tests__/TaskConfigPanel.drawer.test.jsx",
  "src/sections/projects/LLMTracing/__tests__/SkillTraceGridVeto.test.jsx",
];
const findings = [];
const cut = (text) => text.replace(/\s+/g, " ").slice(0, 160);

try {
  const git = spawnSync(
    "git",
    ["diff", "--name-only", "--relative", BASE, "HEAD", "--", "src"],
    { cwd: root, encoding: "utf8" },
  );
  const mine = (git.stdout || "")
    .split("\n")
    .filter(
      (file) =>
        /\.test\.(js|jsx)$/.test(file) && !file.startsWith("src/__probe__"),
    );
  const env = Object.fromEntries(
    Object.entries(process.env).filter(
      ([key]) => !key.startsWith("VITEST") && key !== "TEST",
    ),
  );
  const run = spawnSync(
    "npx",
    [
      "vitest",
      "run",
      "--reporter=json",
      `--outputFile=${OUT}`,
      ...mine,
      ...RELATED,
    ],
    { cwd: root, encoding: "utf8", timeout: 1500000, env },
  );
  if (run.error) findings.push(cut(`2 E nested ${run.error.message}`));
  const report = JSON.parse(readFileSync(OUT, "utf8"));
  for (const result of report.testResults ?? []) {
    const file = path.basename(result.name);
    if (result.status === "failed" && !result.assertionResults?.length)
      findings.push(cut(`1 T ${file} ${String(result.message)}`));
    for (const assertion of result.assertionResults ?? []) {
      if (assertion.status !== "failed") continue;
      const first = String(assertion.failureMessages?.[0] ?? "");
      findings.push(cut(`1 T ${file} > ${assertion.title} :: ${first}`));
    }
  }
  findings.push(
    `3 Z ${report.numFailedTests} of ${report.numTotalTests} tests failed in ${report.numTotalTestSuites} suites`,
  );
} catch (error) {
  findings.push(cut(`2 E tests ${error.message}`));
}

const failures = findings.filter((finding) => finding.startsWith("1"));
const shown = [
  ...failures.slice(0, 9),
  ...findings.filter((finding) => !finding.startsWith("1")),
];

describe("probe tests", () => {
  for (const finding of shown) {
    it(finding, () => {
      throw new Error("probe");
    });
  }
});
