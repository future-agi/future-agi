import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SURFACE_BY_ID } from "../launchSurfaces";
import {
  experimentsBasicFromEnv,
  isSurfaceShown,
  setLaunchOverrideForTest,
  shortcutShownIn,
  surfaceShownIn,
  verbShownIn,
} from "../launchSwitch";
import { MADE_REAL, madeRealSurfaceIds } from "../madeReal";
import { sanitizeLaunchSearch } from "../launchSearch";

// The dataset grid's splits and system filters, and the experiments that run
// on a split. The latest table read (get-dataset-table) ignores every
// `system:*` filter and returns no row_meta, so each of these needs its claim
// in a launch build, and the release makes none of them.

const LANE = {
  "dataset.splits": "GRID",
  "dataset.filtersSystem.pills": "GRID",
  "dataset.filtersSystem.expressions": "GRID",
  "exp.new.splitScope": "XP",
};
const IDS = Object.keys(LANE);
// main 11-09 lifted the remaining five 749 holds; they now admit through their claims.
const LIFTED_749 = [
  "list.organize.folders",
  "dataset.settings",
  "exp.new.scope",
  "exp.runControl",
  "evals.dag",
];
const DATASET_PAGE = "/dashboard/develop/9f0c2d1e-1111-4a2b-9c3d-000000000001";
const at = (experimentsBasic, madeReal = madeRealSurfaceIds()) => ({
  launch: true,
  experimentsBasic,
  madeReal: new Set(madeReal),
});

beforeEach(() => {
  // A real launch build: the census-(B) unit-test opt-in is OFF, so the
  // hold layer applies exactly as it does in every app build.
  vi.stubEnv("VITE_DSX_CENSUS_B_TEST", "false");
});
afterEach(() => {
  vi.unstubAllEnvs();
  setLaunchOverrideForTest(null);
  vi.resetModules();
});
const switchOff = () => setLaunchOverrideForTest({ showUnreleased: false });

describe("splits and system filters: hidden until the table read serves them", () => {
  // The registry and gate have no hosted/self-host dimension: both deployment
  // venues use launchState()/surfaceShownIn(). Exercise their captured build
  // env, not a hand-written launch override or a ships literal assertion.
  it.each(IDS)(
    "hides %s through the live gate with no optional build env or test override",
    async (id) => {
      vi.stubEnv("MODE", "production");
      for (const key of [
        "VITE_ENVIRONMENT",
        "VITE_PROTOTYPE_MODE",
        "VITE_EXPERIMENTS_NEW_PAGES",
        "VITE_DSX_CENSUS_B_TEST",
      ])
        vi.stubEnv(key, undefined);
      vi.resetModules();
      const launch = await import("../launchSwitch");
      expect(launch.launchBuildFromEnv({})).toBe(true);
      expect(launch.launchState().launch).toBe(true);
      expect(launch.censusBTestOptIn()).toBe(false);
      expect(launch.launchState().madeReal.has(id)).toBe(false);
      expect(launch.isSurfaceShown(id)).toBe(false);
    },
  );

  it.each(IDS)("keeps %s registered for its lane's claim", (id) => {
    expect(MADE_REAL[LANE[id]]).not.toContain(id);
    expect(SURFACE_BY_ID[id].madeRealBy).toBe(LANE[id]);
    expect(SURFACE_BY_ID[id].requiresClaim).toBe(true);
    // Independent of the experimentsBasic family: no parent, no flag.
    expect(SURFACE_BY_ID[id].parent).toBeUndefined();
    expect(SURFACE_BY_ID[id].experiments).toBeUndefined();
  });

  it.each(IDS)("shows %s again with its claim alone", (id) => {
    for (const basic of [false, true]) {
      expect(surfaceShownIn(id, at(basic)), `basic=${basic}`).toBe(false);
      expect(surfaceShownIn(id, at(basic, [id])), `basic=${basic}`).toBe(true);
    }
  });

  it("stays hidden when unreleased parts are shown, and shows in the prototype", () => {
    for (const basic of [false, true]) {
      setLaunchOverrideForTest({ ...at(basic), showUnreleased: true });
      for (const id of IDS)
        expect(isSurfaceShown(id), `${id} basic=${basic}`).toBe(false);
    }
    setLaunchOverrideForTest({ launch: false });
    for (const id of IDS) expect(isSurfaceShown(id), id).toBe(true);
  });

  it("closes the entry paths: verb, Row view key and deep links", () => {
    for (const basic of [false, true]) {
      const state = at(basic);
      expect(verbShownIn("row.splits", state)).toBe(false);
      expect(shortcutShownIn("row", "splits", state)).toBe(false);
      const search = sanitizeLaunchSearch(
        "?tab=data&splits=hard&split=test&failed=1&fevals=quality&expr=x&q=refund",
        DATASET_PAGE,
        state,
      );
      const kept = new URLSearchParams(search.search);
      for (const key of ["splits", "split", "failed", "fevals", "expr"])
        expect(kept.has(key), `${key} basic=${basic}`).toBe(false);
      expect(kept.get("tab")).toBe("data");
      expect(kept.get("q")).toBe("refund");
    }
  });
});

describe("only these surfaces' switch lines move", () => {
  it.each(LIFTED_749)(
    "admits %s through its claim now that the 749 hold is lifted",
    (id) => {
      expect(surfaceShownIn(id, at(true, [...LIFTED_749]))).toBe(true);
    },
  );

  it("leaves the experimentsBasic contract to its own family", () => {
    switchOff();
    // Explicit build inputs keep their meaning whatever the committed default.
    expect(
      experimentsBasicFromEnv({ VITE_EXPERIMENTS_NEW_PAGES: "true" }),
    ).toBe(true);
    expect(
      experimentsBasicFromEnv({ VITE_EXPERIMENTS_NEW_PAGES: "false" }),
    ).toBe(false);
    // Experiments-flagged surfaces stay dark while the flag is off.
    for (const id of ["dataset.tab.experiments", "dataset.experimentDefaults"])
      expect(surfaceShownIn(id, at(false)), id).toBe(false);
  });

  it("shows the experiments surfaces with showUnreleased on, flag OFF and ON", () => {
    setLaunchOverrideForTest({ showUnreleased: true });
    for (const basic of [false, true])
      for (const id of ["dataset.tab.experiments", "dataset.experimentDefaults"])
        expect(surfaceShownIn(id, at(basic, [])), `${id} ${basic}`).toBe(true);
  });
});
