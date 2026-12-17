/* eslint-env node */
// @vitest-environment node
// Temporary: reports Prettier and ESLint findings and this branch's own test
// failures as test names, which the VM check prints. Removed before handoff.
import { describe, it } from "vitest";
import { readFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import path from "node:path";

const BASE = "3fb9aa777b6";
const root = process.cwd();
const SELF = "src/__probe__/filtersProbe.test.js";
const OUT = "/tmp/filters-probe-vitest.json";
const RELATED = [
  "src/sections/projects/LLMTracing/__tests__/TraceFilterPanel.test.jsx",
  "src/sections/topics/explore/live/__tests__/liveCohort.test.jsx",
  "src/sections/topics/explore/live/__tests__/liveModel.test.js",
  "src/sections/topics/explore/topic/__tests__/LiveTopicDetail.test.jsx",
  "src/sections/insights-hub/__tests__/InsightsHubPage.test.jsx",
  "src/sections/projects/Insights/__tests__/InsightsView.test.jsx",
  "src/sections/projects/__tests__/observeFilterConfig.test.js",
];

const git = spawnSync(
  "git",
  ["diff", "--name-only", "--relative", BASE, "HEAD", "--", "src"],
  { cwd: root, encoding: "utf8" },
);
const changed = (git.stdout || "")
  .split("\n")
  .filter((file) => /\.(js|jsx)$/.test(file) && file !== SELF);

// Where two line lists part, and how they read until they meet again.
function hunks(want, have, limit) {
  const out = [];
  let i = 0;
  let j = 0;
  while (i < want.length && j < have.length && out.length < limit) {
    if (want[i] === have[j]) {
      i += 1;
      j += 1;
      continue;
    }
    let found = null;
    for (let d = 1; d < 14 && !found; d += 1) {
      for (let a = 0; a <= d && !found; a += 1) {
        const b = d - a;
        const line = want[i + a];
        if (line !== undefined && line.trim() && line === have[j + b])
          found = [a, b];
      }
    }
    const [a, b] = found ?? [1, 1];
    out.push({ line: j + 1, want: want.slice(i, i + a), have: have.slice(j, j + b) });
    if (!found) break;
    i += a;
    j += b;
  }
  return out;
}

const flat = (lines) => lines.map((line) => line.trim()).join(" ⏎ ");
const findings = [];

const prettier = await import("prettier");
for (const file of changed) {
  const full = path.join(root, file);
  const source = readFileSync(full, "utf8");
  const options = (await prettier.resolveConfig(full)) ?? {};
  const formatted = await prettier.format(source, {
    ...options,
    filepath: full,
  });
  for (const hunk of hunks(formatted.split("\n"), source.split("\n"), 4)) {
    const name = `${path.basename(file)}:${hunk.line}`;
    findings.push(`P ${name} want ${flat(hunk.want)}`.slice(0, 170));
    findings.push(`P ${name} have ${flat(hunk.have)}`.slice(0, 170));
  }
}

const { ESLint } = await import("eslint");
const eslint = new ESLint({ cwd: root });
for (const result of await eslint.lintFiles(changed)) {
  for (const message of result.messages) {
    if (message.ruleId === "react-refresh/only-export-components") continue;
    if (/HYDRATE_CATEGORICAL_OP/.test(message.message)) continue;
    findings.push(
      `L ${path.basename(result.filePath)}:${message.line} ${message.ruleId} ${message.message}`.slice(
        0,
        170,
      ),
    );
  }
}

const tests = [
  ...changed.filter((file) => /\.test\.(js|jsx)$/.test(file)),
  ...RELATED,
];
spawnSync(
  "npx",
  ["vitest", "run", "--reporter=json", `--outputFile=${OUT}`, ...tests],
  { cwd: root, encoding: "utf8", timeout: 1500000 },
);
let report = null;
try {
  report = JSON.parse(readFileSync(OUT, "utf8"));
} catch {
  findings.push("T no report from the nested run");
}
for (const result of report?.testResults ?? []) {
  if (result.status === "failed" && !result.assertionResults?.length)
    findings.push(
      `T ${path.basename(result.name)} ${String(result.message).split("\n")[0]}`.slice(
        0,
        170,
      ),
    );
  for (const assertion of result.assertionResults ?? []) {
    if (assertion.status !== "failed") continue;
    const first = String(assertion.failureMessages?.[0] ?? "").split("\n")[0];
    findings.push(
      `T ${path.basename(result.name)} > ${assertion.title} :: ${first}`.slice(
        0,
        170,
      ),
    );
  }
}
findings.push(
  `Z summary ${changed.length} files, ${report?.numFailedTests ?? "?"} of ${report?.numTotalTests ?? "?"} tests failed`,
);

describe("probe", () => {
  for (const finding of findings) {
    it(finding, () => {
      throw new Error("probe");
    });
  }
});
