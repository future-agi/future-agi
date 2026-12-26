#!/usr/bin/env node
/* eslint-env node */
/* eslint-disable no-console */
// Fails on ESLint errors and warnings a change adds to the files it touches.
// What a file already had before the change isn't reported.
//
//   yarn lint:changed                  # since the merge-base with origin/dev
//   yarn lint:changed --base up/main   # explicit base ref
//
// Reads the working tree, so uncommitted and untracked files count too.
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ESLint } from "eslint";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(__dirname, "..");
const SOURCE_FILE = /\.(jsx?|tsx?)$/;

const git = (...args) =>
  execFileSync("git", args, {
    cwd: frontendRoot,
    encoding: "utf8",
    maxBuffer: 64 * 1024 * 1024,
  });

// Some rules name a line in their text, which moves when anything above it does.
const keyOf = ({ ruleId, message }) =>
  `${ruleId} ${message.replace(/\(at line \d+\)/g, "")}`;

/**
 * The messages the change added. They are matched by rule and text, not by
 * line, so moving a line doesn't report it and an import left unused does.
 */
export const addedMessages = (
  messages,
  text,
  baseMessages = [],
  baseText = "",
) => {
  const remaining = new Map();
  baseMessages.forEach((m) =>
    remaining.set(keyOf(m), (remaining.get(keyOf(m)) ?? 0) + 1),
  );
  const lines = text.split("\n");
  const baseLines = new Set(baseText.split("\n"));
  const isOldLine = (m) => baseLines.has(lines[m.line - 1]);
  return [...messages]
    .sort((a, b) => Number(isOldLine(b)) - Number(isOldLine(a)))
    .filter((m) => {
      const left = remaining.get(keyOf(m)) ?? 0;
      if (left) remaining.set(keyOf(m), left - 1);
      return !left;
    })
    .sort((a, b) => a.line - b.line);
};

// [{ file, basePath }], relative to frontend/; basePath is null for a new file.
const changedFiles = (mergeBase) => {
  const tracked = git(
    "diff",
    "--name-status",
    "-z",
    "--relative",
    "--diff-filter=AMR",
    "--find-renames",
    mergeBase,
    "--",
    "src",
  )
    .split("\0")
    .filter(Boolean);
  const files = [];
  for (let i = 0; i < tracked.length; ) {
    const status = tracked[i++];
    const original = tracked[i++];
    const file = status.startsWith("R") ? tracked[i++] : original;
    files.push({ file, basePath: status === "A" ? null : original });
  }
  git("ls-files", "--others", "--exclude-standard", "-z", "--", "src")
    .split("\0")
    .filter(Boolean)
    .forEach((file) => files.push({ file, basePath: null }));
  return files.filter(({ file }) => SOURCE_FILE.test(file));
};

const lint = async (eslint, text, file) => {
  const [result] = await eslint.lintText(text, {
    filePath: path.join(frontendRoot, file),
  });
  return result?.messages ?? [];
};

async function main() {
  const flag = process.argv.indexOf("--base");
  const ref =
    flag > -1
      ? process.argv[flag + 1]
      : process.env.DS_LINT_BASE || "origin/dev";
  const mergeBase = git("merge-base", "HEAD", ref).trim();
  const eslint = new ESLint({ cwd: frontendRoot });

  let count = 0;
  let checked = 0;
  for (const { file, basePath } of changedFiles(mergeBase)) {
    if (await eslint.isPathIgnored(path.join(frontendRoot, file))) continue;
    checked += 1;
    const text = fs.readFileSync(path.join(frontendRoot, file), "utf8");
    const messages = await lint(eslint, text, file);
    if (!messages.length) continue;
    const baseText = basePath ? git("show", `${mergeBase}:./${basePath}`) : "";
    const baseMessages = basePath ? await lint(eslint, baseText, basePath) : [];
    for (const m of addedMessages(messages, text, baseMessages, baseText)) {
      count += 1;
      const level = m.severity === 2 ? "error" : "warning";
      console.log(
        `${file}:${m.line}:${m.column}  ${level}  ${m.message}  ${m.ruleId}`,
      );
    }
  }
  console.log(
    `\nlint:changed: ${count} problem(s) added since ${ref} (${mergeBase.slice(0, 9)}), ${checked} file(s) checked.`,
  );
  process.exit(count ? 1 : 0);
}

if (
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)
) {
  await main();
}
