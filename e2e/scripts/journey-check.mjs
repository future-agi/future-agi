#!/usr/bin/env node
// The customer's-journey check for flow specs (writing-e2e-flows, "The journey rule").
//
// A flow signs in through the sign-in page and reaches the feature by clicks and typing. This reads
// the flow specs a branch adds or changes and lists what skips the journey: a page.goto other than
// the sign-in page, script run in the page, faked or rewritten requests, and a browser test that
// never signs in through the page. In a new spec every line is checked; in a changed spec, the tests
// whose body the change touches and every changed line outside a test (a hook, a helper). A line
// marked `// journey: <reason>` (on the line or the line above) is allowed and listed for the reviewer.
//
//   node e2e/scripts/journey-check.mjs                     # specs changed against the merge base with origin/dev
//   node e2e/scripts/journey-check.mjs --base origin/main  # another base
//   node e2e/scripts/journey-check.mjs flows/a/b.spec.ts   # these files, whole
//
// Exit 0: nothing found. Exit 1: findings. Exit 2: usage or git error.
// Static only: a helper in e2e/lib/ that jumps or injects a sign-in is not seen here; the film
// route's trace check sees it at run time.

import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

export const FRONT_DOOR = "/auth/jwt/login";
// The page sign-in helper the harness provides; a test that calls it signs in through the page.
export const SIGN_IN_HELPER = "signInThroughPage";

const RULES = [
  {
    name: "goto",
    re: /\.goto\(\s*(['"`])([^'"`]*)\1/g,
    check: (m) => m[2] !== FRONT_DOOR,
  },
  { name: "goto", re: /\.goto\(\s*(?!['"`])/g },
  {
    name: "page script",
    re: /\.(evaluate|evaluateAll|evaluateHandle|\$eval|\$\$eval|dispatchEvent|setContent|addInitScript|exposeFunction|exposeBinding|addScriptTag|addStyleTag)\(/g,
  },
  {
    name: "request faking",
    re: /\.(route|routeFromHAR|routeWebSocket|unroute|setExtraHTTPHeaders)\(/g,
  },
];
const MARK = /\/\/\s*journey:\s*\S/;
const MARK_LINE = /^\s*\/\/\s*journey:\s*\S/;
// A test, not a hook or describe: test('…', test.only('…', base('…', and the like.
const TEST_START =
  /^\s*(test|base|it)(\.(only|skip|fixme|fail|slow))?\(\s*['"`]/;

const stripComment = (line) => line.replace(/(^|\s)\/\/.*$/, "");

// The tests in a spec, each with its 1-based start and end line. Strings and comments are skipped
// when counting brackets, so a brace inside a locator's text does not end a test early.
export function testBlocks(text) {
  const lines = text.split("\n");
  const blocks = [];
  for (let i = 0; i < lines.length; i++) {
    if (!TEST_START.test(lines[i])) continue;
    let depth = 0;
    let opened = false;
    let quote = null;
    let end = lines.length;
    scanning: for (let j = i; j < lines.length; j++) {
      const line = lines[j];
      for (let k = 0; k < line.length; k++) {
        const c = line[k];
        if (quote) {
          if (c === "\\") k++;
          else if (c === quote) quote = null;
          continue;
        }
        if (c === "/" && line[k + 1] === "/") break;
        if (c === "'" || c === '"' || c === "`") quote = c;
        else if (c === "(" || c === "{") {
          depth++;
          opened = true;
        } else if (c === ")" || c === "}") {
          depth--;
          if (opened && depth === 0) {
            end = j + 1;
            break scanning;
          }
        }
      }
      if (quote !== "`") quote = null;
    }
    blocks.push({ start: i + 1, end });
    i = end - 1;
  }
  return blocks;
}

function hitsOn(lines, i, file) {
  const out = [];
  const code = stripComment(lines[i]);
  for (const rule of RULES) {
    rule.re.lastIndex = 0;
    for (const m of code.matchAll(rule.re)) {
      if (rule.check && !rule.check(m)) continue;
      const marked =
        MARK.test(lines[i]) || (i > 0 && MARK_LINE.test(lines[i - 1]));
      out.push({
        file,
        line: i + 1,
        rule: rule.name,
        marked,
        text: lines[i].trim().slice(0, 120),
      });
    }
  }
  return out;
}

// changed: null checks the whole file; a Set of 1-based line numbers checks the tests those lines
// touch and the changed lines outside any test.
export function scan(text, file = "", changed = null) {
  const lines = text.split("\n");
  const blocks = testBlocks(text);
  const touched = blocks.filter(
    (b) =>
      changed === null || [...changed].some((n) => n >= b.start && n <= b.end),
  );
  const inTest = (n) => blocks.some((b) => n >= b.start && n <= b.end);
  const lineSet = new Set();
  for (const b of touched)
    for (let n = b.start; n <= b.end; n++) lineSet.add(n);
  for (let n = 1; n <= lines.length; n++)
    if (!inTest(n) && (changed === null || changed.has(n))) lineSet.add(n);

  const hits = [...lineSet]
    .sort((a, b) => a - b)
    .flatMap((n) => hitsOn(lines, n - 1, file));
  for (const b of touched) {
    const body = lines
      .slice(b.start - 1, b.end)
      .map(stripComment)
      .join("\n");
    if (!/\bpage\b/.test(body)) continue; // browserless
    const signsIn =
      body.includes(`goto('${FRONT_DOOR}'`) ||
      body.includes(`goto("${FRONT_DOOR}"`) ||
      body.includes(`goto(\`${FRONT_DOOR}\``) ||
      new RegExp(`\\b${SIGN_IN_HELPER}\\(`).test(body);
    if (!signsIn)
      hits.push({
        file,
        line: b.start,
        rule: "no sign-in through the page",
        marked: false,
        text: lines[b.start - 1].trim().slice(0, 120),
      });
  }
  return {
    findings: hits.filter((h) => !h.marked),
    allowed: hits.filter((h) => h.marked),
  };
}

// The new-side line numbers a zero-context diff adds or changes; a pure deletion marks the line
// before it, so a test that only lost lines still counts as touched.
export function changedLines(diff) {
  const out = new Set();
  for (const m of diff.matchAll(/^@@ -\S+ \+(\d+)(?:,(\d+))? @@/gm)) {
    const start = Number(m[1]);
    const count = m[2] === undefined ? 1 : Number(m[2]);
    if (count === 0) out.add(start);
    for (let n = start; n < start + count; n++) out.add(n);
  }
  return out;
}

function git(args, cwd) {
  return execFileSync("git", args, { cwd, encoding: "utf8" }).trim();
}

// Each spec the branch adds (changed: null, the whole file) or modifies (its changed lines).
export function changedSpecs(base, cwd) {
  const top = git(["rev-parse", "--show-toplevel"], cwd);
  const mergeBase = git(["merge-base", base, "HEAD"], top);
  const out = git(
    ["diff", "--name-status", "--diff-filter=AM", mergeBase, "--", "e2e/flows"],
    top,
  );
  return out
    .split("\n")
    .map((row) => row.split("\t"))
    .filter(([, f]) => f && f.endsWith(".spec.ts"))
    .map(([status, f]) => ({
      file: path.join(top, f),
      changed:
        status === "A"
          ? null
          : changedLines(git(["diff", "-U0", mergeBase, "--", f], top)),
    }));
}

function main(argv) {
  let base = "origin/dev";
  const files = [];
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === "--base") base = argv[++i];
    else if (argv[i].startsWith("-")) {
      console.error(`unknown option ${argv[i]}`);
      return 2;
    } else files.push({ file: path.resolve(argv[i]), changed: null });
  }
  let targets;
  try {
    targets = files.length ? files : changedSpecs(base, process.cwd());
  } catch (err) {
    console.error(`journey-check: ${err.message.split("\n")[0]}`);
    return 2;
  }
  const all = { findings: [], allowed: [] };
  for (const t of targets) {
    const r = scan(
      readFileSync(t.file, "utf8"),
      path.relative(process.cwd(), t.file),
      t.changed,
    );
    all.findings.push(...r.findings);
    all.allowed.push(...r.allowed);
  }
  for (const a of all.allowed)
    console.log(`allowed  ${a.file}:${a.line}  ${a.rule}  ${a.text}`);
  for (const f of all.findings)
    console.log(`FOUND    ${f.file}:${f.line}  ${f.rule}  ${f.text}`);
  console.log(
    `journey-check: ${targets.length} spec(s), ${all.findings.length} finding(s), ${all.allowed.length} marked exception(s)`,
  );
  return all.findings.length ? 1 : 0;
}

if (
  process.argv[1] &&
  fileURLToPath(import.meta.url) === path.resolve(process.argv[1])
) {
  process.exitCode = main(process.argv.slice(2));
}
