#!/usr/bin/env node
/* eslint-env node */
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendDir = path.resolve(__dirname, "..");
const baselinePath = path.join(__dirname, "ds-lint-baseline.json");

export function resolveDsArea(filePath, rootDir = frontendDir) {
  const rel = path.relative(rootDir, filePath).replaceAll(path.sep, "/");
  const normalized = rel.startsWith("src/")
    ? rel
    : filePath.replaceAll("\\", "/");
  const srcIdx = normalized.indexOf("src/");
  const underSrc = srcIdx >= 0 ? normalized.slice(srcIdx + 4) : normalized;
  const parts = underSrc.split("/").filter(Boolean);
  if (parts[0] === "sections" && parts[1]) {
    return `sections/${parts[1]}`;
  }
  if (parts[0]) {
    return parts[0];
  }
  return "other";
}

export function summarizeDsResults(results, rootDir = frontendDir) {
  let errors = 0;
  let files = 0;
  const byRule = {
    "ds-no-non-solar-icon": 0,
    "ds-no-bare-dialog": 0,
    "no-restricted-syntax": 0,
  };
  const byArea = {};

  for (const file of results) {
    const area = resolveDsArea(file.filePath || "", rootDir);
    if (!(area in byArea)) {
      byArea[area] = 0;
    }
    if (file.errorCount > 0) {
      files += 1;
      errors += file.errorCount;
      byArea[area] += file.errorCount;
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

  const sortedByArea = Object.fromEntries(
    Object.entries(byArea).sort(([a], [b]) => a.localeCompare(b)),
  );
  return { errors, files, byRule, byArea: sortedByArea };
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
  const areaCeilings = baseline.byArea || {};
  const allAreas = new Set([
    ...Object.keys(areaCeilings),
    ...Object.keys(summary.byArea || {}),
  ]);
  for (const area of [...allAreas].sort()) {
    const actual = summary.byArea?.[area] || 0;
    const allowed = Object.prototype.hasOwnProperty.call(areaCeilings, area)
      ? areaCeilings[area]
      : 0;
    if (actual > allowed) {
      failures.push(
        `DS lint area "${area}" errors (${actual}) exceed committed baseline (${allowed}).`,
      );
    }
  }
  return { ok: failures.length === 0, failures };
}

function runFullDsLint() {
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
  return JSON.parse(stdout);
}

function main() {
  const writeBaseline = process.argv.includes("--write");
  const results = runFullDsLint();
  const summary = summarizeDsResults(results, frontendDir);

  if (writeBaseline) {
    const nextBaseline = {
      maxErrors: summary.errors,
      maxFiles: summary.files,
      byRule: summary.byRule,
      byArea: summary.byArea,
    };
    fs.writeFileSync(
      baselinePath,
      `${JSON.stringify(nextBaseline, null, 2)}\n`,
      "utf8",
    );
    console.log(
      `Wrote ${path.relative(frontendDir, baselinePath)}: errors=${summary.errors} files=${summary.files} areas=${Object.keys(summary.byArea).length}`,
    );
    return;
  }

  const baseline = JSON.parse(fs.readFileSync(baselinePath, "utf8"));
  const verdict = evaluateBaseline(summary, baseline);

  console.log(
    `[DS baseline] errors=${summary.errors}/${baseline.maxErrors} files=${summary.files}/${baseline.maxFiles} areas=${Object.keys(summary.byArea).length} icons=${summary.byRule["ds-no-non-solar-icon"]}/${baseline.byRule["ds-no-non-solar-icon"]} dialogs=${summary.byRule["ds-no-bare-dialog"]}/${baseline.byRule["ds-no-bare-dialog"]} syntax=${summary.byRule["no-restricted-syntax"]}/${baseline.byRule["no-restricted-syntax"]}`,
  );

  if (!verdict.ok) {
    for (const f of verdict.failures) {
      console.error(`FAIL: ${f}`);
    }
    process.exit(1);
  }
  console.log(
    "PASS: full-tree DS lint is at or below the committed per-area baseline.",
  );
}

if (
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)
) {
  main();
}
