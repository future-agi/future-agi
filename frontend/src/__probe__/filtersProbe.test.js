/* eslint-env node */
// Temporary: reports Prettier and ESLint findings as test names, which the
// VM check prints. Removed before handoff.
import { describe, it } from "vitest";
import { readFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import path from "node:path";

const BASE = "3fb9aa777b6";
const root = process.cwd();
// Files whose base already fails Prettier: checked after the others.
const BASE_UNFORMATTED = [
  "src/sections/projects/LLMTracing/TraceFilterPanel.jsx",
  "src/sections/projects/LLMTracing/FilterChips.jsx",
  "src/sections/projects/LLMTracing/__tests__/FilterChips.test.jsx",
];
const lint = [];
const pretty = [];
const notes = [];
const cut = (text) => text.replace(/\s+/g, " ").slice(0, 160);

let changed = [];
try {
  const git = spawnSync(
    "git",
    ["diff", "--name-only", "--relative", BASE, "HEAD", "--", "src"],
    { cwd: root, encoding: "utf8" },
  );
  changed = (git.stdout || "")
    .split("\n")
    .filter(
      (file) => /\.(js|jsx)$/.test(file) && !file.startsWith("src/__probe__"),
    );
} catch (error) {
  notes.push(cut(`4 E git ${error.message}`));
}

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
    out.push({
      line: j + 1,
      want: want.slice(i, i + a),
      have: have.slice(j, j + b),
    });
    if (!found) break;
    i += a;
    j += b;
  }
  return out;
}
const flat = (lines) => lines.map((line) => line.trim()).join(" ⏎ ");

try {
  const { ESLint } = await import("eslint");
  const eslint = new ESLint({ cwd: root });
  for (const result of await eslint.lintFiles(changed)) {
    for (const message of result.messages) {
      if (message.ruleId === "react-refresh/only-export-components") continue;
      // Warnings the base already has.
      if (/HYDRATE_CATEGORICAL_OP/.test(message.message)) continue;
      if (/buildSessionFilterFields|'rawOptions'/.test(message.message))
        continue;
      const file = path.basename(result.filePath);
      lint.push(cut(`2 L ${file}:${message.line} ${message.message}`));
    }
  }
} catch (error) {
  notes.push(cut(`4 E eslint ${error.message}`));
}

try {
  const prettier = await import("prettier");
  const mine = changed.filter((file) => !BASE_UNFORMATTED.includes(file));
  for (const file of [...mine, ...BASE_UNFORMATTED]) {
    const full = path.join(root, file);
    const source = readFileSync(full, "utf8");
    const options = (await prettier.resolveConfig(full)) ?? {};
    const formatted = await prettier.format(source, {
      ...options,
      filepath: full,
    });
    let found = hunks(formatted.split("\n"), source.split("\n"), 2);
    if (BASE_UNFORMATTED.includes(file)) {
      // Only the hunks this branch wrote: lines the base does not hold.
      const base = spawnSync("git", ["show", `${BASE}:./${file}`], {
        cwd: root,
        encoding: "utf8",
        maxBuffer: 64 * 1024 * 1024,
      }).stdout;
      const all = hunks(formatted.split("\n"), source.split("\n"), 400);
      notes.push(`4 Z ${path.basename(file)} ${all.length} hunks in all`);
      found = all
        .filter((hunk) => hunk.have.some((line) => !base.includes(line)))
        .slice(0, 2);
    }
    for (const hunk of found) {
      const name = `${path.basename(file)}:${hunk.line}`;
      pretty.push(cut(`3 P ${name} a want ${flat(hunk.want)}`));
      pretty.push(cut(`3 P ${name} b have ${flat(hunk.have)}`));
    }
  }
  notes.push(`4 Z ${pretty.length / 2} format hunks`);
} catch (error) {
  notes.push(cut(`4 E prettier ${error.message}`));
}

// The VM summary prints 25 failing names; the nested tests' probe takes 11.
const shownLint = lint.slice(0, 3);
const room = 13 - shownLint.length - notes.length;
const findings = [
  ...shownLint,
  ...pretty.slice(0, Math.max(0, room)),
  ...notes,
];

describe("probe", () => {
  for (const finding of findings) {
    it(finding, () => {
      throw new Error("probe");
    });
  }
});
