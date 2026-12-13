/* eslint-env node */
/* eslint-disable no-console */
// Reports new restricted imports in changed files and other design-system
// diagnostics on added lines, so existing screens don't have to migrate at once.
//
//   node scripts/lint-ds-changed.mjs                  # base: nearest of origin/dev, origin/main
//   node scripts/lint-ds-changed.mjs --base up/dev    # explicit base ref
//
// Compares the working tree with the merge-base, so uncommitted edits count too.
import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { ESLint } from "eslint";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(__dirname, "..");
const DEFAULT_BASES = ["origin/dev", "origin/main"];

const git = (...args) =>
  execFileSync("git", args, {
    cwd: frontendRoot,
    encoding: "utf8",
    maxBuffer: 512 * 1024 * 1024,
  }).trim();

const tryGit = (...args) => {
  try {
    return git(...args);
  } catch {
    return null;
  }
};

const argBase = (() => {
  const i = process.argv.indexOf("--base");
  return i > -1 ? process.argv[i + 1] : process.env.DS_LINT_BASE;
})();

// The nearest base wins, so a hotfix branch cut from main isn't diffed against dev.
const resolveMergeBase = () => {
  const candidates = argBase ? [argBase] : DEFAULT_BASES;
  let best = null;
  for (const ref of candidates) {
    const mergeBase = tryGit("merge-base", "HEAD", ref);
    if (!mergeBase) continue;
    const distance = Number(
      tryGit("rev-list", "--count", `${mergeBase}..HEAD`),
    );
    if (!best || distance < best.distance) best = { ref, mergeBase, distance };
  }
  if (!best) {
    console.error(
      `lint:ds:changed: no merge-base with ${candidates.join(" or ")}`,
    );
    process.exit(2);
  }
  return best;
};

const repoRoot = git("rev-parse", "--show-toplevel");

// Read paths from Git's NUL-delimited raw records. The patches follow in
// the same order; only their hunk ranges (not their quoted paths) matter.
const addedLines = (mergeBase) => {
  const diff = git(
    "diff",
    "--raw",
    "--patch",
    "-z",
    "-U0",
    "--diff-filter=AMR",
    "--find-renames",
    "--no-relative",
    "--no-ext-diff",
    "--no-color",
    mergeBase,
    "--",
    // A plain pathspec `*` crosses directories, so this covers all of src.
    "src/*.js",
    "src/*.jsx",
    "src/*.ts",
    "src/*.tsx",
  );
  const byFile = new Map();
  if (!diff) return byFile;
  const boundary = diff.indexOf("\0\0");
  if (boundary < 0) throw new Error("Missing patch after Git raw records");
  const raw = diff.slice(0, boundary).split("\0");
  for (let i = 0; i < raw.length; ) {
    const status = raw[i++].split(" ").at(-1);
    const original = raw[i++];
    const file = status.startsWith("R") ? raw[i++] : original;
    byFile.set(path.resolve(repoRoot, file), {
      basePath: status === "A" ? null : original,
      lines: new Set(),
    });
  }

  const files = byFile.values();
  let current;
  for (const line of diff.slice(boundary + 2).split("\n")) {
    if (line.startsWith("diff --git ")) {
      current = files.next().value;
      if (!current) throw new Error("Unexpected extra file in Git patch");
    } else if (line.startsWith("@@")) {
      const [, start, count = "1"] = line.match(/\+(\d+)(?:,(\d+))?/);
      for (let n = 0; n < Number(count); n += 1) {
        current.lines.add(Number(start) + n);
      }
    }
  }
  if (!files.next().done) throw new Error("Missing file in Git patch");
  return byFile;
};

const { ref, mergeBase } = resolveMergeBase();
const changed = addedLines(mergeBase);
const files = [...changed.keys()];

const eslint = new ESLint({
  cwd: frontendRoot,
  useEslintrc: false,
  rulePaths: [path.join(__dirname, "eslint-rules")],
  overrideConfigFile: path.join(frontendRoot, ".eslintrc.ds.cjs"),
});
const results = files.length ? await eslint.lintFiles(files) : [];

// Editing the module path of a multiline import can flag an unchanged specifier
// line. Compare imports file-wide; keep styling checks scoped to added lines.
const isImportMessage = ({ ruleId, nodeType }) =>
  ruleId === "ds-no-bare-dialog" ||
  ruleId === "no-restricted-imports" ||
  (ruleId === "no-restricted-syntax" && /^(Import|Export)/.test(nodeType));

const baseImportCounts = async (basePath) => {
  const counts = new Map();
  const base = tryGit("show", `${mergeBase}:${basePath}`);
  if (base === null) return counts;
  const [result] = await eslint.lintText(base, {
    filePath: path.resolve(repoRoot, basePath),
  });
  // An ignored original path has no baseline diagnostics.
  for (const m of result?.messages ?? []) {
    if (isImportMessage(m)) {
      counts.set(m.message, (counts.get(m.message) ?? 0) + 1);
    }
  }
  return counts;
};

let count = 0;
let warnings = 0;
for (const result of results) {
  const { basePath, lines } = changed.get(result.filePath);
  let hits = result.messages.filter(
    (m) =>
      m.message.includes("[DS]") && (isImportMessage(m) || lines.has(m.line)),
  );
  if (basePath && hits.some(isImportMessage)) {
    const before = await baseImportCounts(basePath);
    // Match unchanged lines first so a new alias is reported on its own line.
    hits.sort((a, b) => Number(lines.has(a.line)) - Number(lines.has(b.line)));
    hits = hits.filter((m) => {
      const remaining = before.get(m.message);
      if (!isImportMessage(m) || !remaining) return true;
      before.set(m.message, remaining - 1);
      return false;
    });
  }
  for (const m of hits) {
    const isError = m.severity === 2;
    if (isError) count += 1;
    else warnings += 1;
    console.log(
      `${path.relative(frontendRoot, result.filePath)}:${m.line}:${m.column}  ${isError ? "error" : "warning"}  ${m.message}`,
    );
  }
}

console.log(
  `\nlint:ds:changed: ${count} design-system error(s) and ${warnings} warning(s) introduced since ${ref} (${mergeBase.slice(0, 9)}), ${files.length} file(s) checked.`,
);
process.exit(count ? 1 : 0);
