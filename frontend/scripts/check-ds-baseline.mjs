#!/usr/bin/env node
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendDir = path.resolve(__dirname, "..");
const baselinePath = path.join(__dirname, "ds-lint-baseline.json");

export function areaForFile(filePath, rootDir = frontendDir) {
  const normalized = path.relative(rootDir, filePath).split(path.sep).join("/");
  const sectionMatch = normalized.match(/^src\/sections\/([^/]+)/);
  if (sectionMatch) return `sections/${sectionMatch[1]}`;
  if (normalized.startsWith("src/pages/")) return "pages";
  if (normalized.startsWith("src/components/")) return "components";
  return "other";
}

export function summarizeDsResults(results, rootDir = frontendDir) {
  let errors = 0;
  let files = 0;
  const byRule = {};
  const byArea = {};

  for (const file of results) {
    if (file.errorCount > 0) {
      files += 1;
      errors += file.errorCount;
      const area = areaForFile(file.filePath || "", rootDir);
      byArea[area] = (byArea[area] || 0) + file.errorCount;
    }
    for (const msg of file.messages || []) {
      if (msg.severity !== 2) continue;
      const rule = msg.ruleId || "no-restricted-syntax";
      byRule[rule] = (byRule[rule] || 0) + 1;
    }
  }

  return { errors, files, byRule, byArea };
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
    const actual = summary.byRule?.[rule] || 0;
    if (actual > maxCount) {
      failures.push(
        `DS lint rule "${rule}" errors (${actual}) exceed committed baseline (${maxCount}).`,
      );
    }
  }
  const baselineAreas = baseline.byArea || {};
  for (const [area, actual] of Object.entries(summary.byArea || {})) {
    const maxCount = Object.prototype.hasOwnProperty.call(baselineAreas, area)
      ? baselineAreas[area]
      : 0;
    if (actual > maxCount) {
      failures.push(
        `DS lint area "${area}" errors (${actual}) exceed committed baseline (${maxCount}).`,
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
  const summary = summarizeDsResults(results, frontendDir);
  const verdict = evaluateBaseline(summary, baseline);

  console.log(
    `[DS baseline] errors=${summary.errors}/${baseline.maxErrors} files=${summary.files}/${baseline.maxFiles} areas=${Object.keys(summary.byArea).length}`,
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
