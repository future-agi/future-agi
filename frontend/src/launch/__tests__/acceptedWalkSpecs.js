/* eslint-env node */
import { existsSync } from "node:fs";
import { resolve } from "node:path";

// Exact accepted walk/spec provenance for claims whose walks may not have a
// FLOWS.md heading. This is not an alternate grammar for arbitrary walk IDs.
export const ACCEPTED_WALK_SPECS = Object.freeze([
  {
    slot: "IN",
    id: "hf.revision",
    walk: "DATA-E2E-014",
    spec: "e2e/flows/datasets/huggingface-revision.spec.ts",
    paths: [],
  },
  {
    slot: "COLLAB",
    id: "dataset.audit",
    walk: "DSX-WALK-COLLAB-16",
    spec: "e2e/flows/dsx-walks/dataset.audit.spec.ts",
    paths: ["/model-hub/audit/"],
  },
  {
    slot: "COLLAB",
    id: "dataset.rowExtras.activity",
    walk: "DSX-WALK-COLLAB-11",
    spec: "e2e/flows/dsx-walks/dataset.rowExtras.activity.spec.ts",
    paths: ["/model-hub/datasets/{dataset_id}/rows/{row_id}/activity/"],
  },
  {
    slot: "COLLAB",
    id: "dataset.collab.translate",
    walk: "DSX-WALK-COLLAB-14",
    spec: "e2e/flows/dsx-walks/dataset.collab.translate.spec.ts",
    paths: ["/model-hub/datasets/{dataset_id}/translate/"],
  },
  {
    slot: "EVAL",
    id: "evals.jury",
    walk: "DSX-WALK-EVAL-93",
    spec: "e2e/flows/dsx-walks/evals.jury.spec.ts",
    paths: ["/model-hub/eval-templates/{template_id}/composite/jury/"],
  },
  {
    slot: "EVAL",
    id: "dataset.evalScoring",
    walk: "DSX-WALK-EVAL-92",
    spec: "e2e/flows/dsx-walks/dataset.evalScoring.spec.ts",
    paths: [],
  },
  {
    slot: "EVAL",
    id: "evals.agreementTools",
    walk: "DSX-WALK-EVAL-95",
    spec: "e2e/flows/dsx-walks/evals.agreementTools.spec.ts",
    paths: ["/model-hub/eval-templates/{template_id}/improve/"],
  },
  {
    slot: "GRID",
    id: "dataset.rowApiPath",
    walk: "DSX-WALK-GRID-15",
    spec: "e2e/flows/dsx-walks/dataset.rowApiPath.spec.ts",
    paths: [],
  },
  {
    slot: "XP",
    id: "exp.new.record",
    walk: "DSX-WALK-XP-12",
    spec: "e2e/flows/dsx-walks/exp.new.record.spec.ts",
    paths: ["/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/record/"],
  },
  {
    slot: "RES",
    id: "exp.results.evalVersionImpact",
    walk: "DSX-WALK-RES-64",
    spec: "e2e/flows/dsx-walks/exp.results.evalVersionImpact.spec.ts",
    paths: [
      "/model-hub/eval-templates/{template_id}/versions/{version}/preview/",
    ],
  },
  {
    slot: "RES",
    id: "palette.runs",
    walk: "DSX-WALK-RES-67",
    spec: "e2e/flows/dsx-walks/palette.runs.spec.ts",
    // The dataset-runs path retains its existing Summary walk provenance.
    paths: [],
  },
  {
    slot: "RES",
    id: "exp.results.traces",
    walk: "DSX-WALK-RES-63",
    spec: "e2e/flows/dsx-walks/exp.results.traces.spec.ts",
    paths: [],
  },
  {
    slot: "GRID",
    id: "dataset.versions",
    walk: "DSX-WALK-GRID-11",
    spec: "e2e/flows/dsx-walks/dataset.versions.spec.ts",
    paths: [
      "/model-hub/datasets/{dataset_id}/versions/",
      "/model-hub/datasets/{dataset_id}/versions/{version_id}/",
      "/model-hub/datasets/{dataset_id}/versions/{version_id}/table/",
      "/model-hub/datasets/{dataset_id}/versions/{version_id}/changes/",
    ],
  },
]);

export const acceptedSpecExists = ({ spec }) =>
  existsSync(resolve(process.cwd(), "..", spec));

/** True only for an exact accepted slot, surface/path, walk and existing spec. */
export function acceptedSpecProvenance(slot, value, walk, kind = "claims") {
  return ACCEPTED_WALK_SPECS.some(
    (entry) =>
      entry.slot === slot &&
      entry.walk === walk &&
      (kind === "claims" ? entry.id === value : entry.paths.includes(value)) &&
      acceptedSpecExists(entry),
  );
}

// Bound entries cannot borrow a different registered heading, nor can another
// surface borrow one of these accepted walks.
export const hasAcceptedSpecBinding = (value, walk) =>
  ACCEPTED_WALK_SPECS.some(
    (entry) =>
      entry.id === value || entry.paths.includes(value) || entry.walk === walk,
  );
