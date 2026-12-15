/* eslint-env node */
import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { ACCEPTED_WALK_SPECS } from "./acceptedWalkSpecs";

// A MADE_REAL claim or path names the two-tenant walk that proves it. That
// walk's spec must be final: a spec that calls itself a draft ("Draft
// until ...") or whose walks are test.fixme proves nothing, so the claim
// cannot stand on it. Specs are bound by exact path, never by searching for
// the walk id: other flows in this repository use the same id namespace.

/**
 * Surfaces whose walks were drafts or test.fixme when they were claimed.
 * They stay out of MADE_REAL and MADE_REAL_PATHS until each walk has a
 * recorded passing managed two-tenant run.
 */
export const UNPROVEN_CLAIMS = Object.freeze([
  {
    slot: "RES",
    id: "exp.leaderboards",
    walk: "DSX-WALK-RES-66",
    paths: [
      "/model-hub/leaderboards/",
      "/model-hub/leaderboards/{leaderboard_id}/",
    ],
  },
  {
    slot: "COLLAB",
    id: "dataset.collab.corrections",
    walk: "DSX-WALK-COLLAB-04",
    paths: [
      "/model-hub/datasets/{dataset_id}/corrections/",
      "/model-hub/datasets/{dataset_id}/corrections/{correction_id}/",
    ],
  },
  {
    slot: "COLLAB",
    id: "dataset.collab.reviews",
    walk: "DSX-WALK-COLLAB-03",
    paths: [
      "/model-hub/datasets/{dataset_id}/result-reviews/",
      "/model-hub/review-links/{token}/",
      "/model-hub/review-links/{token}/items/{item_id}/",
    ],
  },
  {
    slot: "COLLAB",
    id: "dataset.collab.sendToQa",
    walk: "DSX-WALK-COLLAB-03",
    paths: [
      "/model-hub/annotation-queues/{queue_id}/invites/",
      "/model-hub/annotation-queues/{queue_id}/invites/{invite_id}/",
    ],
  },
  {
    slot: "COLLAB",
    id: "dataset.share",
    walk: "DSX-WALK-COLLAB-03",
    paths: [
      "/model-hub/datasets/{dataset_id}/access/",
      "/model-hub/workspaces/{workspace_id}/sharing-policy/",
    ],
  },
  {
    slot: "SRC",
    id: "exp.new.runningSources",
    walk: "EXP-E2E-008",
    paths: [],
  },
]);

/** A walk's spec when it is not e2e/flows/dsx-walks/<claimed id>.spec.ts. */
export const WALK_SPECS = Object.freeze({
  "DSX-WALK-RES-66": "e2e/flows/dsx-walks/exp.leaderboards.spec.ts",
  "DSX-WALK-COLLAB-03": "e2e/flows/dsx-walks/dataset.collab.reviews.spec.ts",
  "DSX-WALK-COLLAB-04":
    "e2e/flows/dsx-walks/dataset.collab.corrections.spec.ts",
  "EXP-E2E-008": "e2e/flows/experiments/running-sources.spec.ts",
});

/**
 * Walks cited by claims that came over with the release line while their
 * specs did not. Frozen: entries are only removed (when the spec lands, the
 * check below reads it); a new claim must cite a spec that is here.
 */
export const SPECS_NOT_IN_TREE = Object.freeze([
  "DATA-E2E-004",
  "DATA-E2E-006",
  "DATA-E2E-008",
  "DATA-E2E-009",
  "DATA-E2E-014",
  "DATA-E2E-016",
  "DATA-E2E-020",
  "DATA-E2E-021",
  "DATA-E2E-024",
  "DATA-E2E-037",
  "DATA-E2E-048",
  "DATA-E2E-049",
  "DATA-E2E-179",
  "DATA-E2E-182",
  "DSX-WALK-COLLAB-02",
  "DSX-WALK-COLLAB-11",
  "DSX-WALK-COLLAB-14",
  "DSX-WALK-COLLAB-16",
  "DSX-WALK-EVAL-02",
  "DSX-WALK-EVAL-03",
  "DSX-WALK-EVAL-04",
  "DSX-WALK-EVAL-06",
  "DSX-WALK-EVAL-07",
  "DSX-WALK-EVAL-08",
  "DSX-WALK-EVAL-81",
  "DSX-WALK-EVAL-84",
  "DSX-WALK-EVAL-85",
  "DSX-WALK-EVAL-87",
  "DSX-WALK-EVAL-88",
  "DSX-WALK-EVAL-92",
  "DSX-WALK-EVAL-93",
  "DSX-WALK-EVAL-95",
  "DSX-WALK-GRID-11",
  "DSX-WALK-GRID-13",
  "DSX-WALK-GRID-15",
  "DSX-WALK-IN-01",
  "DSX-WALK-IN-02",
  "DSX-WALK-IN-04",
  "DSX-WALK-IN-05",
  "DSX-WALK-IN-12",
  "DSX-WALK-IN-13",
  "DSX-WALK-IN-15",
  "DSX-WALK-ORG-51",
  "DSX-WALK-ORG-52",
  "DSX-WALK-ORG-53",
  "DSX-WALK-ORG-55",
  "DSX-WALK-RES-21",
  "DSX-WALK-RES-51",
  "DSX-WALK-RES-52",
  "DSX-WALK-RES-61",
  "DSX-WALK-RES-63",
  "DSX-WALK-RES-64",
  "DSX-WALK-RES-67",
  "DSX-WALK-SRC-01",
  "DSX-WALK-XP-12",
  "EVAL-E2E-017",
  "EVAL-E2E-018",
  "EVAL-E2E-072",
  "EVAL-E2E-080",
  "EXP-E2E-005",
  "EXP-E2E-006",
  "EXP-E2E-009",
  "EXP-E2E-010",
  "EXP-E2E-014",
  "PREWALK-E2E-001",
  "PROMPT-E2E-002",
  "PROMPT-E2E-007",
  "SET-E2E-016",
]);

/** Why a spec's text cannot prove a claim: "draft" and/or "fixme". */
export function specDefects(text) {
  const out = [];
  if (/\bDraft until\b/.test(text)) out.push("draft");
  if (/\btest(?:\.describe)?\.fixme\s*\(/.test(text)) out.push("fixme");
  return out;
}

/** The spec paths an entry's walk may live at, by exact binding. */
export function specCandidates({ slot, kind, value, walk }) {
  const out = new Set();
  if (walk && WALK_SPECS[walk]) out.add(WALK_SPECS[walk]);
  for (const entry of ACCEPTED_WALK_SPECS)
    if (
      entry.slot === slot &&
      entry.walk === walk &&
      (kind === "claims" ? entry.id === value : entry.paths.includes(value))
    )
      out.add(entry.spec);
  if (kind === "claims") out.add(`e2e/flows/dsx-walks/${value}.spec.ts`);
  return [...out];
}

/** A repository file's text, or null when absent (tests run in frontend/). */
export function readRepoFile(rel) {
  const file = resolve(process.cwd(), "..", rel);
  return existsSync(file) ? readFileSync(file, "utf8") : null;
}

/**
 * Every reason an entry's walk does not prove it: no walk id, no spec (and
 * the walk is not in the frozen not-in-tree list), or a spec that is a draft
 * or test.fixme. Entries are `{slot, kind, value, walk}`.
 */
export function walkSpecViolations(
  entries,
  { read = readRepoFile, notInTree = SPECS_NOT_IN_TREE } = {},
) {
  const out = [];
  for (const entry of entries) {
    const { slot, kind, value, walk } = entry;
    if (!walk) {
      out.push({ slot, kind, value, walk, reason: "no-walk" });
      continue;
    }
    const found = specCandidates(entry)
      .map((spec) => [spec, read(spec)])
      .filter(([, text]) => text !== null);
    if (!found.length) {
      if (!notInTree.includes(walk))
        out.push({ slot, kind, value, walk, reason: "missing-spec" });
      continue;
    }
    for (const [spec, text] of found)
      for (const reason of specDefects(text))
        out.push({ slot, kind, value, walk, spec, reason });
  }
  return out;
}
