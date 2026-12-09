import { afterEach, describe, expect, it } from "vitest";
import { claimedResultSurfaceShown } from "src/sections/experiment-detail/resultSurfaceGate";
import { absentTemplateOf, absentTemplates } from "../absentPathGuard";
import { launchRedirect } from "../launchRoutes";
import { isSurfaceShown, setLaunchOverrideForTest } from "../launchSwitch";
import { MADE_REAL, MADE_REAL_PATHS, madeRealSurfaceIds } from "../madeReal";

const surfaces = ["exp.results.evalVersionImpact", "exp.results.traces"];
const preview =
  "/model-hub/eval-templates/{template_id}/versions/{version}/preview/";
const oldTraces =
  "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/traces/";
const state = (overrides = {}) => ({
  launch: true,
  experimentsBasic: true,
  showUnreleased: false,
  madeReal: madeRealSurfaceIds(),
  ...overrides,
});

afterEach(() => setLaunchOverrideForTest(null));

describe("accepted result surface claims", () => {
  it.each(surfaces)("shows %s through its own result gate", (id) => {
    setLaunchOverrideForTest(state());
    expect(MADE_REAL.RES).toContain(id);
    expect(isSurfaceShown(id)).toBe(true);
    expect(claimedResultSurfaceShown(id)).toBe(true);
  });

  it.each(surfaces)(
    "keeps %s gated without its claim or experiment flag",
    (id) => {
      const without = madeRealSurfaceIds();
      without.delete(id);
      for (const showUnreleased of [false, true]) {
        setLaunchOverrideForTest(state({ madeReal: without, showUnreleased }));
        expect(claimedResultSurfaceShown(id)).toBe(false);
        setLaunchOverrideForTest(
          state({ experimentsBasic: false, showUnreleased }),
        );
        expect(claimedResultSurfaceShown(id)).toBe(false);
      }
    },
  );

  it("shows claimed result surfaces and hides the matrix route when its claim is removed", () => {
    setLaunchOverrideForTest(state());
    for (const tab of ["matrix", "paths"])
      expect(
        launchRedirect(
          { pathname: `/dashboard/develop/experiment/e1/${tab}` },
          state(),
        ) !== null,
        tab,
      ).toBe(false);
    for (const id of [
      "exp.results.matrix",
      "exp.results.paths",
      "exp.results.iterateDock",
      "exp.results.bestOf",
    ])
      expect(isSurfaceShown(id), id).toBe(true);
    const withoutMatrix = madeRealSurfaceIds();
    withoutMatrix.delete("exp.results.matrix");
    const unbacked = state({ madeReal: withoutMatrix });
    setLaunchOverrideForTest(unbacked);
    expect(
      launchRedirect(
        { pathname: "/dashboard/develop/experiment/e1/matrix" },
        unbacked,
      ) !== null,
    ).toBe(true);
    expect(isSurfaceShown("exp.results.matrix")).toBe(false);
  });

  it("allows the served run traces route without claiming the stale nested alias", () => {
    expect(
      absentTemplateOf("/model-hub/experiment-runs/run-id/traces/"),
    ).toBeNull();
    expect(MADE_REAL_PATHS.RES).not.toContain(oldTraces);
    expect(
      absentTemplateOf(
        "/model-hub/experiments/v2/experiment-id/runs/run-id/traces/",
      ),
    ).toBe(oldTraces);
  });

  it("releases claimed evaluation preview and served result templates while refusing unbacked ones", () => {
    expect(MADE_REAL_PATHS.RES).toContain(preview);
    expect(
      absentTemplateOf(
        "/model-hub/eval-templates/template-id/versions/v2/preview/?run_id=run-id",
      ),
    ).toBeNull();
    const without = new Set(
      MADE_REAL_PATHS.RES.filter((path) => path !== preview),
    );
    expect(absentTemplates(undefined, without)).toContain(preview);
    for (const url of [
      "/model-hub/datasets/d1/best-of/",
      "/model-hub/datasets/d1/baseline/",
      "/model-hub/r4/runs/r1/paths/",
      "/model-hub/experiments/v2/e1/runs/",
    ])
      expect(absentTemplateOf(url), url).toBeNull();
    for (const url of [
      "/model-hub/experiments/v2/e1/runs/r1/results/",
      "/model-hub/experiments/v2/e1/runs/r1/traces/",
      "/model-hub/eval-templates/create-remote/",
      "/agentcc/decisions/models/",
    ])
      expect(absentTemplateOf(url), url).not.toBeNull();
  });
});
