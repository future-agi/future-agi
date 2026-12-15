#!/usr/bin/env node
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendDir = path.resolve(__dirname, "..");
const baselinePath = path.join(__dirname, "ds-lint-baseline.json");

export function summarizeDsResults(results) {
  let errors = 0;
  let files = 0;
  const byRule = {
    "ds-no-non-solar-icon": 0,
    "ds-no-bare-dialog": 0,
    "no-restricted-syntax": 0,
  };
  for (const file of results) {
    if (file.errorCount > 0) {
      files += 1;
      errors += file.errorCount;
    }
    for (const msg of file.messages || []) {
      if (msg.severity !== 2) continue;
      if (msg.ruleId === "ds-no-non-solar-icon") {
        byRule["ds-no-non-solar-icon"] += 1;
      } else if (msg.ruleId === "ds-no-bare-dialog") {
        byRule["ds-no-bare-dialog"] += 1;
      } else {
        byRule["no-restricted-syntax"] += 1;
      }
    }
  }
  return { errors, files, byRule };
}

export function evaluateBaseline(summary, baseline) {
  const failures = [];
  if (summary.errors > baseline.maxErrors) {
    failures.push(
      `Total DS lint errors (${summary.errors}) exceed committed baseline (${baseline.maxErrors}).`,
    );
  }
  if (summary.files > baseline.maxFiles) {
    failures.push(
      `Files with DS lint errors (${summary.files}) exceed committed baseline (${baseline.maxFiles}).`,
    );
  }
  for (const [rule, maxCount] of Object.entries(baseline.byRule || {})) {
    const actual = summary.byRule[rule] || 0;
    if (actual > maxCount) {
      failures.push(
        `DS lint rule "${rule}" errors (${actual}) exceed committed baseline (${maxCount}).`,
      );
    }
  }
  return { ok: failures.length === 0, failures };
}

function main() {
  const baseline = JSON.parse(fs.readFileSync(baselinePath, "utf8"));
  const eslintBin = path.join(frontendDir, "node_modules", ".bin", "eslint");
  let stdout = "";
  try {
    stdout = execFileSync(
      eslintBin,
      [
        "--no-eslintrc",
        "--rulesdir",
        "scripts/eslint-rules",
        "-c",
        ".eslintrc.ds.cjs",
        "src/**/*.{js,jsx,ts,tsx}",
        "-f",
        "json",
      ],
      { cwd: frontendDir, encoding: "utf8", maxBuffer: 64 * 1024 * 1024 },
    );
  } catch (err) {
    if (typeof err.stdout === "string" && err.stdout.trim().startsWith("[")) {
      stdout = err.stdout;
    } else {
      console.error("Failed to execute DS lint:", err.message);
      process.exit(2);
    }
  }

  const results = JSON.parse(stdout);
  const summary = summarizeDsResults(results);
  const verdict = evaluateBaseline(summary, baseline);

  console.log(
    `[DS baseline] errors=${summary.errors}/${baseline.maxErrors} files=${summary.files}/${baseline.maxFiles} icons=${summary.byRule["ds-no-non-solar-icon"]}/${baseline.byRule["ds-no-non-solar-icon"]} dialogs=${summary.byRule["ds-no-bare-dialog"]}/${baseline.byRule["ds-no-bare-dialog"]} syntax=${summary.byRule["no-restricted-syntax"]}/${baseline.byRule["no-restricted-syntax"]}`,
  );

  if (!verdict.ok) {
    for (const f of verdict.failures) {
      console.error(`FAIL: ${f}`);
    }
    process.exit(1);
  }
  console.log("PASS: full-tree DS lint is at or below the committed baseline.");
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main();
}
