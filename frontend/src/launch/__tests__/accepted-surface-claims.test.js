/* eslint-env node */
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { absentTemplateOf, absentTemplates } from "../absentPathGuard";
import { SURFACE_BY_ID } from "../launchSurfaces";
import {
  isSurfaceShown,
  rowTabShownIn,
  setLaunchOverrideForTest,
  surfaceShownIn,
  verbShownIn,
} from "../launchSwitch";
import { sanitizeLaunchSearch } from "../launchSearch";
import * as madeReal from "../madeReal";
import { WIZARD_SETTING_SURFACE, wizardSettingShown } from "../wizardSettings";
import {
  ACCEPTED_WALK_SPECS,
  acceptedSpecExists,
  acceptedSpecProvenance,
} from "./acceptedWalkSpecs";
import { SHIPPED_SHOWN, blockEntries, claimViolations } from "./registryClaims";
import { resolvePathOwners } from "./registryPathOwners";
import { moduleWithClaims, sourceWithClaims } from "./registryClaimSets";

const source = readFileSync(
  resolve(process.cwd(), "src/launch/madeReal.js"),
  "utf8",
);
const state = (experimentsBasic = true) => ({
  launch: true,
  experimentsBasic,
  madeReal: madeReal.madeRealSurfaceIds(),
});
const requiresBasic = new Set([
  "exp.new.record",
  "palette.runs",
  "exp.results.evalVersionImpact",
  "exp.results.traces",
]);
const check = (set, flows = "") =>
  claimViolations({
    ...moduleWithClaims(madeReal, set),
    source: sourceWithClaims(source, set),
    flows,
  });
const claimSet = ({ slot, id, walk, paths }) => ({
  claims: { [slot]: [{ id, comment: walk }] },
  paths: { [slot]: paths.map((path) => ({ id: path, comment: walk })) },
});

beforeEach(() =>
  setLaunchOverrideForTest({ ...state(), showUnreleased: false }),
);
afterEach(() => setLaunchOverrideForTest(null));

describe("accepted surface claims", () => {
  it("pins each surface and owned path to its exact accepted walk and existing spec", () => {
    expect(ACCEPTED_WALK_SPECS).toHaveLength(13);
    expect(ACCEPTED_WALK_SPECS.flatMap(({ paths }) => paths)).toHaveLength(11);
    for (const entry of ACCEPTED_WALK_SPECS) {
      const { slot, id, walk, spec, paths } = entry;
      expect(SURFACE_BY_ID[id].madeRealBy, id).toBe(slot);
      expect(spec).toBe(
        id === "hf.revision"
          ? "e2e/flows/datasets/huggingface-revision.spec.ts"
          : `e2e/flows/dsx-walks/${id}.spec.ts`,
      );
      expect(acceptedSpecExists(entry), spec).toBe(true);
      expect(acceptedSpecProvenance(slot, id, walk), id).toBe(true);
      expect(blockEntries(source, slot, "claims")).toContainEqual({
        value: id,
        walk,
      });
      for (const path of paths) {
        expect(blockEntries(source, slot, "paths")).toContainEqual({
          value: path,
          walk,
        });
        expect(acceptedSpecProvenance(slot, path, walk, "paths"), path).toBe(
          true,
        );
      }
      // A walked path whose pinned owner is another surface of the same slot
      // stays backed by that owner's own claim in the live registry (the
      // improve path belongs to evals.agreement); nothing else is excused.
      const owners = resolvePathOwners();
      const backedByLiveOwner = (v) =>
        v.code === "path-without-surface" &&
        paths.includes(v.value) &&
        owners[v.value].some(
          (owner) =>
            owner !== id &&
            SURFACE_BY_ID[owner].madeRealBy === slot &&
            madeReal.MADE_REAL[slot].includes(owner),
        );
      expect(
        check(claimSet(entry)).filter((v) => !backedByLiveOwner(v)),
        id,
      ).toEqual([]);
    }
  });

  it("shows each accepted surface, and one that ships hidden only while its individual claim is present", () => {
    for (const { id } of ACCEPTED_WALK_SPECS) {
      expect(isSurfaceShown(id), id).toBe(true);
      const without = state();
      without.madeReal.delete(id);
      // Owner order: a surface in the shipped-shown set needs no claim,
      // unless it is claim-required, which hides without its own claim.
      expect(surfaceShownIn(id, without), id).toBe(
        SHIPPED_SHOWN.has(id) && !SURFACE_BY_ID[id].claimRequired,
      );
      expect(surfaceShownIn(id, state(false)), id).toBe(!requiresBasic.has(id));
    }
  });

  it("retains the experiment flag for recording and palette runs", () => {
    expect(WIZARD_SETTING_SURFACE.moreSettings).toBe("exp.new.record");
    for (const basic of [false, true]) {
      setLaunchOverrideForTest({ ...state(basic), showUnreleased: false });
      expect(isSurfaceShown("exp.new")).toBe(basic);
      expect(isSurfaceShown("exp.new.record")).toBe(basic);
      expect(wizardSettingShown("moreSettings")).toBe(basic);
      expect(isSurfaceShown("palette.runs")).toBe(basic);
      expect(verbShownIn("run.open", state(basic))).toBe(basic);
    }
    const without = state();
    without.madeReal.delete("exp.new.record");
    without.madeReal.delete("palette.runs");
    setLaunchOverrideForTest({ ...without, showUnreleased: false });
    // Both ship shown, so dropping the claims changes nothing while the flag
    // is on; the flag-off loop above pins the experiments gate.
    expect(wizardSettingShown("moreSettings")).toBe(true);
    expect(verbShownIn("run.open", without)).toBe(true);
  });

  it("allows only the newly backed paths and preserves the existing runs provenance", () => {
    for (const { paths } of ACCEPTED_WALK_SPECS)
      for (const path of paths) {
        expect(absentTemplates()).not.toContain(path);
        const without = madeReal.madeRealPathTemplates();
        without.delete(path);
        expect(absentTemplates(undefined, without)).toContain(path);
        const url = path.replace(/\{[^}]+\}/g, "fixture-id");
        expect(absentTemplateOf(url)).toBeNull();
        expect(absentTemplateOf(url.replace(/\/$/, ""))).toBeNull();
      }
    expect(
      blockEntries(source, "RES", "paths").filter(
        ({ value }) => value === "/model-hub/datasets/{dataset_id}/runs/",
      ),
    ).toEqual([
      {
        value: "/model-hub/datasets/{dataset_id}/runs/",
        walk: "DSX-WALK-RES-51",
      },
    ]);
    expect(madeReal.MADE_REAL_PATHS.XP).not.toContain(
      "/model-hub/datasets/{dataset_id}/runs/",
    );
    for (const path of [
      "/model-hub/datasets/d1/runs/",
      "/model-hub/datasets/d1/rows/r1/",
      "/model-hub/develops/create-dataset-from-huggingface/",
      "/model-hub/develops/get-huggingface-dataset-config/",
      "/model-hub/develops/d1/add_rows_from_huggingface/",
      "/model-hub/develops/d1/get_evals_list/",
      "/model-hub/develops/d1/edit_and_run_user_eval/e1/",
    ])
      expect(absentTemplateOf(path), path).toBeNull();
  });

  it("shows the shared Activity tab with its comment controls and keys", () => {
    expect(madeReal.madeRealSurfaceIds().has("dataset.rowTab.activity")).toBe(
      false,
    );
    expect(rowTabShownIn("activity", state())).toBe(true);
    expect(isSurfaceShown("dataset.collab.comments")).toBe(true);
    const query =
      "?rowTab=activity&ract=edits&rcs=open&rcompose=1&ranchor=field";
    const page = "/dashboard/develop/d1";
    const clean = sanitizeLaunchSearch(query, page, state());
    expect([...new URLSearchParams(clean.search).keys()]).toEqual([
      "rowTab",
      "ract",
      "rcs",
      "rcompose",
      "ranchor",
    ]);
    // Every part of the host ships shown, so removing a claim changes nothing.
    const without = state();
    without.madeReal.delete("dataset.rowExtras.activity");
    expect(rowTabShownIn("activity", without)).toBe(true);
    expect(sanitizeLaunchSearch(query, page, without).changed).toBe(false);
  });

  it("leaves unbacked and unwalked surfaces unclaimed, hidden, and their paths refused", () => {
    for (const id of [
      "evals.remote",
      "evals.extras",
      "models.decision",
      "errors.requestId",
      "shell.protoOnly",
      "falcon.protoChip",
    ]) {
      expect(madeReal.madeRealSurfaceIds().has(id), id).toBe(false);
      expect(isSurfaceShown(id), id).toBe(false);
      expect(SHIPPED_SHOWN.has(id), id).toBe(false);
    }
    for (const template of [
      "/agentcc/decisions/models/",
      "/model-hub/eval-templates/create-remote/",
      "/model-hub/eval-templates/{template_id}/remote/",
      "/model-hub/r4/connect/tokens/",
      "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/results/",
      "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/traces/",
    ]) {
      expect(madeReal.madeRealPathTemplates().has(template), template).toBe(
        false,
      );
      expect(
        absentTemplateOf(template.replace(/\{[^}]+\}/g, "fixture-id")),
      ).toBe(template);
    }
  });
});

describe("accepted spec provenance boundaries", () => {
  it("rejects arbitrary walk identifiers even when they have the right syntax", () => {
    for (const entry of ACCEPTED_WALK_SPECS) {
      const walk = "DSX-WALK-COLLAB-999";
      expect(check(claimSet({ ...entry, walk }))).toContainEqual({
        code: "unknown-walk",
        slot: entry.slot,
        value: entry.id,
        detail: walk,
      });
    }
    expect(
      check({
        claims: { IN: [{ id: "dataset.upload", comment: "DSX-WALK-IN-999" }] },
      }),
    ).toContainEqual({
      code: "unknown-walk",
      slot: "IN",
      value: "dataset.upload",
      detail: "DSX-WALK-IN-999",
    });
  });

  it("rejects mismatched surfaces, slots and path walks even with registered headings", () => {
    for (const entry of ACCEPTED_WALK_SPECS) {
      const unrelated = "DATA-E2E-003";
      expect(
        check(
          claimSet({ ...entry, walk: unrelated }),
          `### ${unrelated} — registered`,
        ),
      ).toContainEqual({
        code: "unknown-walk",
        slot: entry.slot,
        value: entry.id,
        detail: unrelated,
      });
      const slot = entry.slot === "IN" ? "COLLAB" : "IN";
      expect(acceptedSpecProvenance(slot, entry.id, entry.walk)).toBe(false);
      expect(check(claimSet({ ...entry, slot }))).toContainEqual({
        code: "wrong-slot",
        slot,
        value: entry.id,
        detail: entry.slot,
      });
      expect(
        check(
          { claims: { IN: [{ id: "dataset.upload", comment: entry.walk }] } },
          `### ${entry.walk} — registered`,
        ),
      ).toContainEqual({
        code: "unknown-walk",
        slot: "IN",
        value: "dataset.upload",
        detail: entry.walk,
      });
      for (const path of entry.paths) {
        const set = claimSet(entry);
        set.paths[entry.slot] = [{ id: path, comment: unrelated }];
        expect(check(set, `### ${unrelated} — registered`)).toContainEqual({
          code: "unknown-walk",
          slot: entry.slot,
          value: path,
          detail: unrelated,
        });
      }
    }
  });

  it("rejects a missing accepted spec instead of falling back to a heading", () => {
    const entry = ACCEPTED_WALK_SPECS[0];
    const originalSpec = entry.spec;
    entry.spec = "e2e/flows/datasets/absent-accepted-walk.spec.ts";
    try {
      expect(acceptedSpecExists(entry)).toBe(false);
      expect(check(claimSet(entry), `### ${entry.walk} — registered`)).toEqual([
        {
          code: "unknown-walk",
          slot: entry.slot,
          value: entry.id,
          detail: entry.walk,
        },
      ]);
    } finally {
      entry.spec = originalSpec;
    }
  });
});
