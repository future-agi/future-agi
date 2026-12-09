import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { absentTemplateOf } from "../absentPathGuard";
import { SURFACE_BY_ID } from "../launchSurfaces";
import { setLaunchOverrideForTest, surfaceShownIn } from "../launchSwitch";
import * as madeReal from "../madeReal";
import { blockEntries, claimViolations } from "./registryClaims";
import { moduleWithClaims, sourceWithClaims } from "./registryClaimSets";
import { acceptedSpecProvenance } from "./acceptedWalkSpecs";

const read = (path) =>
  readFileSync(resolve(process.cwd(), "src", path), "utf8");
const source = read("launch/madeReal.js");
const flows = readFileSync(
  resolve(process.cwd(), "..", "e2e", "FLOWS.md"),
  "utf8",
);
const WALKED = [
  ["RES", "exp.results.addToDataset", "DSX-WALK-RES-21", true],
  ["RES", "exp.results.summary", "DSX-WALK-RES-51", true],
  ["IN", "dataset.addBlankRow", "DSX-WALK-IN-01", false],
  ["IN", "dataset.imports.blankGrid", "DSX-WALK-IN-02", false],
  ["IN", "dataset.upload", "DSX-WALK-IN-04", false],
  ["ORG", "dataset.duplicateMove", "DSX-WALK-ORG-51", false],
  ["ORG", "dataset.list.columns", "DSX-WALK-ORG-52", false],
  ["ORG", "dataset.switcher", "DSX-WALK-ORG-53", false],
  ["ORG", "list.organize.star", "DSX-WALK-ORG-55", false],
  ["EVAL", "dataset.evalVersionNotice", "DSX-WALK-EVAL-02", false],
  ["EVAL", "dataset.evalVersions", "DSX-WALK-EVAL-03", false],
  ["EVAL", "dataset.experimentDefaults", "DSX-WALK-EVAL-04", true],
  ["EVAL", "evals.createOutputType", "DSX-WALK-EVAL-06", false],
  ["EVAL", "evals.groups", "DSX-WALK-EVAL-07", false],
  ["EVAL", "exp.new.evalCardChips", "DSX-WALK-EVAL-08", true],
  ["EVAL", "evals.agreement", "DSX-WALK-EVAL-81", false],
  ["EVAL", "exp.new.readsTable", "DSX-WALK-EVAL-84", true],
  ["EVAL", "exp.new.savedInputReads", "DSX-WALK-EVAL-85", true],
  ["EVAL", "palette.glossary", "DSX-WALK-EVAL-87", false],
  ["EVAL", "shell.notFound.page", "DSX-WALK-EVAL-88", false],
  ["SRC", "dataset.sdkRunTraces", "DSX-WALK-SRC-01", false],
  ["IN", "hf.revision", "DATA-E2E-014", false],
  ["COLLAB", "dataset.audit", "DSX-WALK-COLLAB-16", false],
  ["COLLAB", "dataset.rowExtras.activity", "DSX-WALK-COLLAB-11", false],
  ["COLLAB", "dataset.collab.translate", "DSX-WALK-COLLAB-14", false],
  ["EVAL", "evals.jury", "DSX-WALK-EVAL-93", false],
  ["EVAL", "dataset.evalScoring", "DSX-WALK-EVAL-92", false],
  ["GRID", "dataset.rowApiPath", "DSX-WALK-GRID-15", false],
  ["XP", "exp.new.record", "DSX-WALK-XP-12", true],
  ["RES", "palette.runs", "DSX-WALK-RES-67", true],
  ["RES", "exp.results.evalVersionImpact", "DSX-WALK-RES-64", true],
  ["RES", "exp.results.traces", "DSX-WALK-RES-63", true],
  ["GRID", "dataset.versions", "DSX-WALK-GRID-11", false],
];
const state = (experimentsBasic) => ({
  launch: true,
  experimentsBasic,
  madeReal: madeReal.madeRealSurfaceIds(),
});

beforeEach(() => setLaunchOverrideForTest({ showUnreleased: false }));
afterEach(() => setLaunchOverrideForTest(null));

describe("registered launch walk claims", () => {
  it("claims each walked owner once in its assigned slot with registered provenance", () => {
    for (const [slot, id, walk] of WALKED) {
      expect(SURFACE_BY_ID[id].madeRealBy, id).toBe(slot);
      expect(
        Object.entries(madeReal.MADE_REAL).flatMap(([key, ids]) =>
          ids.filter((value) => value === id).map(() => key),
        ),
        id,
      ).toEqual([slot]);
      expect(
        blockEntries(source, slot, "claims").filter(
          (entry) => entry.value === id,
        ),
        id,
      ).toEqual([{ value: id, walk }]);
      expect(source, id).toContain(`"${id}", // ${walk}`);
      if (!acceptedSpecProvenance(slot, id, walk))
        expect(flows, id).toContain(`### ${walk} `);
    }
    expect(
      claimViolations({
        ...madeReal,
        source,
        flows,
        live: madeReal.madeRealSurfaceIds(),
      }),
    ).toEqual([]);
  });

  it("shows the live claims while retaining the experiment flag for wizard surfaces", () => {
    for (const basic of [false, true]) {
      for (const [, id, , requiresBasic] of WALKED)
        expect(surfaceShownIn(id, state(basic)), `${id} basic=${basic}`).toBe(
          !requiresBasic || basic,
        );
    }
  });

  it("shows the shared Activity host and claimed Results owners while keeping unserved routes refused", () => {
    expect(madeReal.madeRealSurfaceIds().has("dataset.rowTab.activity")).toBe(
      false,
    );
    expect(surfaceShownIn("dataset.rowTab.activity", state(true))).toBe(true);
    // Both exp.results.matrix and exp.results.iterateDock are claimed in RES;
    // matrix still ships hidden so dropping its claim hides it.
    for (const id of ["exp.results.matrix", "exp.results.iterateDock"]) {
      expect(madeReal.madeRealSurfaceIds().has(id), id).toBe(true);
      expect(surfaceShownIn(id, state(true)), id).toBe(true);
    }
    const withoutMatrix = state(true);
    withoutMatrix.madeReal.delete("exp.results.matrix");
    expect(surfaceShownIn("exp.results.matrix", withoutMatrix)).toBe(false);
    for (const template of [
      "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/results/",
      "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/traces/",
      "/model-hub/eval-templates/create-remote/",
      "/agentcc/decisions/models/",
    ]) {
      expect(madeReal.madeRealPathTemplates().has(template), template).toBe(
        false,
      );
      expect(
        absentTemplateOf(template.replace(/\{[^}]+\}/g, "fixture-id")),
      ).toBe(template);
    }
  });

  // Judge improvement runs on the workspace's own key and is claimed by its
  // two-organization walk (DSX-WALK-EVAL-95); without the claim it hides.
  // Stored agreement stays claimed and shown.
  it("shows stored agreement and judge improvement only with its walk claim", () => {
    for (const basic of [false, true]) {
      expect(surfaceShownIn("evals.agreement", state(basic))).toBe(true);
      expect(surfaceShownIn("evals.agreementTools", state(basic))).toBe(true);
      const without = state(basic);
      without.madeReal.delete("evals.agreementTools");
      expect(surfaceShownIn("evals.agreementTools", without)).toBe(false);
    }
    expect(madeReal.madeRealSurfaceIds().has("evals.agreementTools")).toBe(
      true,
    );
    const agreement = read("sections/evals/alignment/AgreementTab.jsx");
    expect(agreement).toContain(
      [
        "const AgreementTab = (props) =>",
        '  isSurfaceShown("evals.agreementTools") ? (',
        "    <AdvancedAgreementTab {...props} />",
        "  ) : (",
        "    <StoredAgreement key={props.templateId} templateId={props.templateId} />",
        "  );",
      ].join("\n"),
    );
    expect(agreement).toContain(
      "mode={data?.improvement?.mode ?? data?.improve_mode ?? null}",
    );
    expect(read("sections/evals/alignment/ImproveJudgePanel.jsx")).toContain(
      "  if (!mode) return null;\n  if (!target)",
    );
    expect(
      absentTemplateOf("/model-hub/eval-templates/template-id/agreement/"),
    ).toBeNull();
    // Improve is let through by its walk claim (DSX-WALK-EVAL-95).
    const improve = "/model-hub/eval-templates/{template_id}/improve/";
    expect(madeReal.madeRealPathTemplates().has(improve)).toBe(true);
    expect(
      absentTemplateOf("/model-hub/eval-templates/template-id/improve/"),
    ).toBeNull();
  });
});

describe("accepted Results claim boundaries", () => {
  it.each(["exp.results.summary", "exp.results.addToDataset"])(
    "still rejects %s without its accepted Results walk",
    (id) => {
      const claims = { claims: { RES: [{ id, comment: "DATA-E2E-003" }] } };
      expect(
        claimViolations({
          ...moduleWithClaims(madeReal, claims),
          source: sourceWithClaims(source, claims),
          flows,
        }),
      ).toEqual([{ code: "results-id", slot: "RES", value: id }]);
    },
  );

  it("claims exactly the accepted Results reads and copy templates", () => {
    const entries = blockEntries(source, "RES", "paths");
    expect(entries).toEqual([
      {
        value: "/model-hub/datasets/{dataset_id}/rows/from-results/",
        walk: "DSX-WALK-RES-21",
      },
      {
        value: "/model-hub/datasets/new/rows/from-results/",
        walk: "DSX-WALK-RES-21",
      },
      {
        value: "/model-hub/datasets/{dataset_id}/results/",
        walk: "DSX-WALK-RES-21",
      },
      {
        value: "/model-hub/datasets/{dataset_id}/results/analysis/",
        walk: "DSX-WALK-RES-51",
      },
      {
        value: "/model-hub/datasets/{dataset_id}/runs/",
        walk: "DSX-WALK-RES-51",
      },
      {
        value: "/model-hub/datasets/{dataset_id}/rows/{row_id}/runs/",
        walk: "DATA-E2E-179",
      },
      {
        value:
          "/model-hub/eval-templates/{template_id}/versions/{version}/preview/",
        walk: "DSX-WALK-RES-64",
      },
      {
        value: "/model-hub/datasets/{dataset_id}/derived-metrics/",
        walk: "DSX-WALK-RES-51",
      },
      {
        value: "/model-hub/datasets/{dataset_id}/classification/",
        walk: "DSX-WALK-RES-51",
      },
      {
        value: "/model-hub/datasets/{dataset_id}/baseline/",
        walk: "PREWALK-E2E-001",
      },
      {
        value: "/model-hub/datasets/{dataset_id}/result-columns/",
        walk: "PREWALK-E2E-001",
      },
      {
        value: "/model-hub/datasets/{dataset_id}/result-columns/values/",
        walk: "PREWALK-E2E-001",
      },
      {
        value: "/model-hub/r4/runs/{run_id}/paths/",
        walk: "PREWALK-E2E-001",
      },
      {
        value: "/model-hub/datasets/{dataset_id}/best-of/",
        walk: "DSX-WALK-RES-51",
      },
      {
        value: "/model-hub/experiments/v2/{experiment_id}/runs/",
        walk: "DSX-WALK-RES-52",
      },
      {
        value: "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/session/",
        walk: "DSX-WALK-RES-52",
      },
      {
        value: "/model-hub/leaderboards/",
        walk: "DSX-WALK-RES-66",
      },
      {
        value: "/model-hub/leaderboards/{leaderboard_id}/",
        walk: "DSX-WALK-RES-66",
      },
      {
        value: "/model-hub/r4/datasets/{dataset_id}/voice-summary/",
        walk: "DSX-WALK-RES-61",
      },
      {
        value: "/model-hub/datasets/{dataset_id}/task-compare/",
        walk: "EXP-E2E-014",
      },
      {
        value: "/model-hub/datasets/{dataset_id}/task-compare/review/",
        walk: "EXP-E2E-014",
      },
      {
        value: "/model-hub/results/match/",
        walk: "EXP-E2E-014",
      },
    ]);
    for (const { value } of entries)
      expect(
        absentTemplateOf(value.replace(/\{[^}]+\}/g, "fixture-id")),
      ).toBeNull();
  });
});

const violationsForWalk = (walk, registered = `### ${walk} — registered`) => {
  const claims = {
    claims: { IN: [{ id: "dataset.upload", comment: walk }] },
  };
  return claimViolations({
    ...moduleWithClaims(madeReal, claims),
    source: sourceWithClaims(source, claims),
    flows: registered,
  });
};

describe("registered walk provenance grammar", () => {
  it("accepts the existing walk format and both identifier widths in every permitted area", () => {
    expect(violationsForWalk("DATA-E2E-003")).toEqual([]);
    for (const area of [
      "IN",
      "ORG",
      "EVAL",
      "COLLAB",
      "SRC",
      "RES",
      "GRID",
      "XP",
    ])
      for (const number of ["01", "123"])
        expect(violationsForWalk(`DSX-WALK-${area}-${number}`)).toEqual([]);
  });

  it("rejects unknown areas and identifiers outside the permitted widths", () => {
    for (const walk of [
      "DSX-WALK-OTHER-01",
      "DSX-WALK-in-01",
      "DSX-WALK-IN-1",
      "DSX-WALK-IN-0001",
    ])
      expect(violationsForWalk(walk), walk).toEqual([
        { code: "missing-walk", slot: "IN", value: "dataset.upload" },
      ]);
  });

  it("requires the claimed walk to appear as a registered heading", () => {
    const walk = "DSX-WALK-IN-04";
    for (const registered of [
      "",
      `Mentioned only in prose: ${walk}`,
      "### DSX-WALK-IN-040 — a different walk",
    ])
      expect(violationsForWalk(walk, registered)).toEqual([
        {
          code: "unknown-walk",
          slot: "IN",
          value: "dataset.upload",
          detail: walk,
        },
      ]);
  });
});
