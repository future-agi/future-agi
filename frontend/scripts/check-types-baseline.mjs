#!/usr/bin/env node
/* eslint-env node */
/* eslint-disable no-console */
// Runs the TypeScript compiler and fails on errors that aren't in
// types-baseline.json, so the ones the code already has don't hide new ones.
//
//   yarn type-check:baseline            # check
//   yarn type-check:baseline --write    # record fewer errors after fixing some
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendDir = path.resolve(__dirname, "..");
const baselinePath = path.join(__dirname, "types-baseline.json");

// "File name differs only in casing": a macOS checkout reports these for a
// folder renamed by case, and CI's file system can't.
const CASING_CODES = new Set(["TS1149", "TS1261"]);

const ERROR_LINE = /^(?:(.+?)\(\d+,\d+\): )?error (TS\d+): /;

export const parseErrors = (output) =>
  output.split("\n").flatMap((line) => {
    const match = line.match(ERROR_LINE);
    if (!match || CASING_CODES.has(match[2])) return [];
    return [{ file: match[1] ?? "tsconfig.json", code: match[2], line }];
  });

// Counted per file and code: line numbers move with every edit, and the
// compiler doesn't always print a union's members in the same order.
export const countErrors = (errors) => {
  const counts = {};
  for (const { file, code } of errors) {
    counts[file] ??= {};
    counts[file][code] = (counts[file][code] ?? 0) + 1;
  }
  return counts;
};

export const compareWithBaseline = (errors, baseline) => {
  const counts = countErrors(errors);
  const allowed = (file, code) => baseline[file]?.[code] ?? 0;
  const added = Object.entries(counts).flatMap(([file, codes]) =>
    Object.entries(codes)
      .filter(([code, count]) => count > allowed(file, code))
      .map(([code, count]) => ({
        file,
        code,
        count,
        allowed: allowed(file, code),
        lines: errors
          .filter((e) => e.file === file && e.code === code)
          .map((e) => e.line),
      })),
  );
  const fixed = Object.entries(baseline).some(([file, codes]) =>
    Object.entries(codes).some(
      ([code, count]) => count > (counts[file]?.[code] ?? 0),
    ),
  );
  return { added, fixed };
};

const runCompiler = () => {
  const { status, stdout, stderr } = spawnSync(
    process.execPath,
    [
      "--max-old-space-size=8192",
      path.join(frontendDir, "node_modules", ".bin", "tsc"),
      "--noEmit",
      "--pretty",
      "false",
      "-p",
      "tsconfig.json",
    ],
    { cwd: frontendDir, encoding: "utf8", maxBuffer: 64 * 1024 * 1024 },
  );
  // A compiler that ran out of memory prints no errors either.
  const finished = status === 0 || /(^|\): )error TS\d+: /m.test(stdout ?? "");
  if (!finished) {
    console.error(`The type check didn't finish (exit ${status}).`);
    console.error(stderr || stdout);
    process.exit(2);
  }
  return parseErrors(stdout);
};

const sortKeys = (object) =>
  Object.fromEntries(
    Object.entries(object).sort(([a], [b]) => (a < b ? -1 : 1)),
  );

function main() {
  const errors = runCompiler();
  if (process.argv.includes("--write")) {
    const counts = countErrors(errors);
    const sorted = sortKeys(
      Object.fromEntries(
        Object.entries(counts).map(([file, codes]) => [file, sortKeys(codes)]),
      ),
    );
    fs.writeFileSync(baselinePath, `${JSON.stringify(sorted, null, 2)}\n`);
    console.log(`Recorded ${errors.length} type error(s).`);
    return;
  }

  const baseline = JSON.parse(fs.readFileSync(baselinePath, "utf8"));
  const { added, fixed } = compareWithBaseline(errors, baseline);
  for (const { file, code, count, allowed, lines } of added) {
    console.error(`\n${file}: ${count} ${code} error(s), ${allowed} recorded`);
    lines.forEach((line) => console.error(`  ${line}`));
  }
  if (added.length) {
    console.error("\nFAIL: fix the new type errors above.");
    process.exit(1);
  }
  console.log(`PASS: no new type errors (${errors.length} already recorded).`);
  if (fixed) {
    console.log("Some are fixed: run `yarn type-check:baseline --write`.");
  }
}

if (
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)
) {
  main();
}
