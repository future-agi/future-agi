// Flow ids and areas read from spec source text, without Playwright. A flow id
// is a whole quoted string literal ('OBS-E2E-001'), which also covers specs
// that build several flows from a table of ids; an area is an `area:` literal.
// e2e-coverage reads them at the PR's base and head to prove `E2E: new <ID>`,
// and `yarn catalog:check` fails if this reading ever disagrees with the flows
// Playwright lists.
import { existsSync, readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

export const FLOW_ID = /['"]([A-Z]+-E2E-\d{3})['"]/g;
const FLOW_AREA = /\barea:\s*['"]([^'"\n]+)['"]/g;
// The id a flow claims is the `id:` literal of its flowAnnotation({...}) call,
// the annotation the catalog check reads back from Playwright. An `id:` in a
// table row or any other object claims nothing here, so flows built from a
// table, and ids only mentioned, are left to the catalog check.
const ANNOTATION_ID = /\bid:\s*['"]([A-Z]+-E2E-\d{3})['"]/;

// The text of each flowAnnotation(...) call, up to its closing parenthesis.
// Strings and comments are skipped, so a bracket inside them does not count.
function annotationCalls(text) {
  const calls = [];
  for (const start of text.matchAll(/\bflowAnnotation\s*\(/g)) {
    let depth = 0;
    let i = start.index + start[0].length - 1;
    for (; i < text.length; i++) {
      const c = text[i];
      if (c === "'" || c === '"' || c === "`") {
        for (i++; i < text.length && text[i] !== c; i++)
          if (text[i] === "\\") i++;
      } else if (c === "/" && text[i + 1] === "/") {
        while (i < text.length && text[i] !== "\n") i++;
      } else if (c === "/" && text[i + 1] === "*") {
        const end = text.indexOf("*/", i + 2);
        i = end === -1 ? text.length : end + 1;
      } else if (c === "(") depth++;
      else if (c === ")" && --depth === 0) break;
    }
    calls.push(text.slice(start.index, i + 1));
  }
  return calls;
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
    for (const call of annotationCalls(text)) {
      const m = ANNOTATION_ID.exec(call);
      if (!m) continue;
      if (!claims.has(m[1])) claims.set(m[1], new Set());
      claims.get(m[1]).add(file);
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
