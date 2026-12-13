// Flow ids and areas read from spec source text, without Playwright. A flow id
// is a whole quoted string literal ('OBS-E2E-001'), which also covers specs
// that build several flows from a table of ids; an area is an `area:` literal.
// e2e-coverage reads them at the PR's base and head to prove `E2E: new <ID>`,
// and `yarn catalog:check` fails if this reading ever disagrees with the flows
// Playwright lists.
import { existsSync, readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

// Flow ids follow `<AREA>-E2E-<nnn>` (with an optional lowercase subcase suffix
// like `AUTH-E2E-022b` or dotted journey leg suffixes like `JRN-E2E-000.L11`,
// `JRN-E2E-003.L1-legacy`, `JRN-E2E-004.L1.baseline`) or `DSX-WALK-<GROUP>-<nn>`.
export const FLOW_ID_PATTERN =
  /(?:[A-Z]+-E2E-\d{3}[a-z]?(?:\.[A-Za-z0-9-]+)*|DSX-WALK-[A-Z]+-\d{2})/;
export const FLOW_ID = new RegExp(`['"](${FLOW_ID_PATTERN.source})['"]`, "g");
const FLOW_AREA = /\barea:\s*['"]([^'"\n]+)['"]/g;
// The id a flow claims is the top-level `id:` literal of the object passed to
// its flowAnnotation({...}) call, the annotation the catalog check reads back
// from Playwright. An `id:` in a table row, a nested or any other object, a
// string or a comment claims nothing here, and neither does a call that is
// commented out; flows built from a table are left to the catalog check.
const CLAIMED_ID = new RegExp(`^['"](${FLOW_ID_PATTERN.source})['"]`);

// The source with comments and the contents of strings and regex literals
// blanked to spaces (delimiters and line breaks kept), so offsets still match
// and only code is read. The ${...} of a template literal is code, read like
// any other, so a template nested inside it is masked on its own.
function codeOnly(text) {
  const out = text.split("");
  const blank = (from, to) => {
    for (let k = from; k < to; k++) if (text[k] !== "\n") out[k] = " ";
  };
  // One entry per open ${, innermost last: the braces opened inside it and
  // not yet closed, so the } that closes it resumes the template around it.
  const subs = [];
  // Blanks template text from `from` to the closing backtick or the next ${,
  // and returns the index of that backtick or of the {.
  const template = (from) => {
    let j = from;
    for (; j < text.length && text[j] !== "`"; j++) {
      if (text[j] === "\\") j++;
      else if (text[j] === "$" && text[j + 1] === "{") {
        blank(from, j);
        subs.push(0);
        return j + 1;
      }
    }
    blank(from, Math.min(j, text.length));
    return j;
  };
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (c === "`") i = template(i + 1);
    else if (c === "{" && subs.length) subs[subs.length - 1]++;
    else if (c === "}" && subs.length) {
      if (subs[subs.length - 1] > 0) subs[subs.length - 1]--;
      else {
        subs.pop();
        i = template(i + 1);
      }
    } else if (c === "'" || c === '"') {
      let j = i + 1;
      while (j < text.length && text[j] !== c) j += text[j] === "\\" ? 2 : 1;
      blank(i + 1, Math.min(j, text.length));
      i = j;
    } else if (c === "/" && text[i + 1] === "/") {
      const end = text.indexOf("\n", i);
      blank(i, end === -1 ? text.length : end);
      i = end === -1 ? text.length : end;
    } else if (c === "/" && text[i + 1] === "*") {
      const end = text.indexOf("*/", i + 2);
      const stop = end === -1 ? text.length : end + 2;
      blank(i, stop);
      i = stop - 1;
    } else if (c === "/" && startsRegex(text, i)) {
      // A regex literal: /couldn't/ must not open a string.
      let j = i + 1;
      let inClass = false;
      for (; j < text.length && text[j] !== "\n"; j++) {
        if (text[j] === "\\") j++;
        else if (text[j] === "[") inClass = true;
        else if (text[j] === "]") inClass = false;
        else if (text[j] === "/" && !inClass) break;
      }
      if (text[j] === "/") {
        blank(i + 1, j);
        i = j;
      }
    }
  }
  return out.join("");
}

// A slash opens a regex where a value is expected: after an operator or an
// opening bracket, or after a keyword such as return. Elsewhere it divides,
// as after a postfix ++ or --, which ends a value (`x++ / 2`).
function startsRegex(text, at) {
  let k = at - 1;
  while (k >= 0 && /\s/.test(text[k])) k--;
  if (text[k] === "+" || text[k] === "-") {
    // A run of one sign reads as pairs from the left: an even run ends in
    // ++ or --, an odd one in a lone + or -, an operator.
    let run = 0;
    while (text[k - run] === text[k]) run++;
    return run % 2 === 1;
  }
  if (k < 0 ||"(,=:[!&|?{};+-*%<>~^".includes(text[k])) return true;
  const word = /([A-Za-z_$][\w$]*)$/.exec(text.slice(Math.max(0, k - 11), k + 1));
  return !!word && ["return", "typeof", "case", "in", "of", "await", "yield", "void", "delete", "new"].includes(word[1]);
}

// The flow ids a spec's flowAnnotation({...}) calls claim, in source order.
export function annotationIds(text) {
  const code = codeOnly(text);
  const ids = [];
  for (const call of code.matchAll(/\bflowAnnotation\s*\(\s*\{/g)) {
    let depth = 0;
    for (let i = call.index + call[0].length - 1; i < code.length; i++) {
      const c = code[i];
      if (c === "{" || c === "[" || c === "(") depth++;
      else if (c === "}" || c === "]" || c === ")") {
        if (--depth === 0) break;
      } else if (depth === 1 && !/[\w$.]/.test(code[i - 1])) {
        const key = /^id\s*:\s*/.exec(code.slice(i, i + 40));
        if (!key) continue;
        const id = CLAIMED_ID.exec(text.slice(i + key[0].length));
        if (id) ids.push(id[1]);
        break;
      }
    }
  }
  return ids;
}

const sortedUnique = (values) => [...new Set(values)].sort();

// `texts` are spec sources (or `git grep` output lines) from e2e/flows only.
export function flowIdsAndAreas(texts) {
  const ids = [];
  const areas = [];
  for (const text of texts) {
    for (const m of text.matchAll(FLOW_ID)) ids.push(m[1]);
    for (const m of text.matchAll(FLOW_AREA)) areas.push(m[1]);
  }
  return { ids: sortedUnique(ids), areas: sortedUnique(areas) };
}

// [path, text] for every spec under e2e/flows, paths relative to `e2eDir`.
export function readFlowSpecFiles(e2eDir) {
  const files = [];
  const walk = (dir) => {
    for (const ent of readdirSync(dir, { withFileTypes: true })) {
      const p = path.join(dir, ent.name);
      if (ent.isDirectory()) walk(p);
      else if (ent.name.endsWith(".spec.ts"))
        files.push([path.relative(e2eDir, p), readFileSync(p, "utf8")]);
    }
  };
  const flows = path.join(e2eDir, "flows");
  if (existsSync(flows)) walk(flows);
  return files.sort(([a], [b]) => a.localeCompare(b));
}

export function readFlowSpecTexts(e2eDir) {
  return readFlowSpecFiles(e2eDir).map(([, text]) => text);
}

// [id, paths] for each flow id that two or more spec files claim. The catalog
// check fails on the same clash, but only on each stack's last shard, after
// every image is built; this reading needs no Playwright, so the planning job
// can refuse it first. Repeats within one spec file are left to that check.
export function duplicateFlowIds(files) {
  const claims = new Map();
  for (const [file, text] of files)
    for (const id of annotationIds(text)) {
      if (!claims.has(id)) claims.set(id, new Set());
      claims.get(id).add(file);
    }
  return [...claims]
    .filter(([, paths]) => paths.size > 1)
    .map(([id, paths]) => [id, [...paths].sort()])
    .sort(([a], [b]) => a.localeCompare(b));
}

// `node flow-ids.mjs --duplicates <e2e dir>`: exit 1 when two specs claim one
// flow id. CI runs the base commit's copy over the candidate's specs as text.
if (
  process.argv[1] === fileURLToPath(import.meta.url) &&
  process.argv[2] === "--duplicates"
) {
  const files = readFlowSpecFiles(process.argv[3] ?? ".");
  // Workflow commands end at a line break, and % starts an escape.
  const escape = (value) =>
    value.replace(/%/g, "%25").replace(/\r/g, "%0D").replace(/\n/g, "%0A");
  const clashes = duplicateFlowIds(files);
  for (const [id, paths] of clashes)
    console.log(
      `::error title=Duplicate flow id::${id} is claimed by ${escape(paths.join(" and "))}; give one of them a free id.`,
    );
  if (clashes.length) process.exit(1);
  if (!files.length)
    console.log(
      "::notice title=Flow id check::No flow specs read; the flow catalog check on the last shard decides.",
    );
  else console.log("Every flow id is claimed by one spec file.");
}
