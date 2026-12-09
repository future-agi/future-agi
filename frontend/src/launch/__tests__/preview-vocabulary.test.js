import { afterEach, describe, expect, it, vi } from "vitest";
import {
  isSurfaceShown,
  setLaunchOverrideForTest,
  surfaceShownIn,
} from "../launchSwitch";
import { madeRealSurfaceIds } from "../madeReal";
import { LAUNCH_SURFACES } from "../launchSurfaces";
import { launchRedirect } from "../launchRoutes";
import { absentTemplateOf, installAbsentPathGuard } from "../absentPathGuard";
import { datasetCaps } from "src/sections/develop/realBackendCaps";
import { experimentSurfaceOf } from "src/sections/experiment-detail-classic/experimentsBasic";
import {
  FRAMEWORKS,
  HARNESSES,
} from "src/sections/common/RunSources/catalogEntries";
import {
  allEntries,
  catalogEntry,
  cardsForKind,
  entriesFor,
  isOffered,
  searchCatalog,
} from "src/sections/common/RunSources/catalog";
import { searchGlossary } from "src/sections/common/ux/glossary";

// Launch-build tests run with the show-unreleased switch off, in the override
// (launchSwitch reads it) and in the export the product modules read. The
// tests "as shipped" leave showUnreleased out of the override and turn the
// export on, as the release build has them.
const unreleased = vi.hoisted(() => ({ shown: false }));
vi.mock("../launchSwitch", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    get SHOW_UNRELEASED_PARTS() {
      return unreleased.shown;
    },
  };
});

afterEach(() => {
  setLaunchOverrideForTest(null);
  unreleased.shown = false;
});

const hidden = ["models.decision", "evals.remote", "evals.extras"];
// Shown in every build, so it needs no switch or claim.
const alwaysShown = ["dataset.collab.comments"];

describe("preview vocabulary does not offer an integration", () => {
  it.each([false, true])(
    "keeps unsupported surfaces hidden and the rest shown with actual capability claims (basic=%s)",
    (experimentsBasic) => {
      const state = {
        launch: true,
        showUnreleased: false,
        experimentsBasic,
        madeReal: madeRealSurfaceIds(),
      };
      setLaunchOverrideForTest(state);
      for (const id of hidden) {
        expect(isSurfaceShown(id), id).toBe(false);
        expect(surfaceShownIn(id, { ...state, launch: false }), id).toBe(true);
      }
      for (const id of alwaysShown) {
        expect(isSurfaceShown(id), id).toBe(true);
      }
      expect(isSurfaceShown("runners.connect")).toBe(true);
      expect(isSurfaceShown("exp.results.matrix")).toBe(experimentsBasic);
      for (const id of ["exp.results.matrix"]) {
        const surface = LAUNCH_SURFACES.find((entry) => entry.id === id);
        for (const route of surface.entries.routes) {
          expect(
            launchRedirect({ pathname: route.sample }, state) === null,
          ).toBe(experimentsBasic);
        }
      }
      expect(isSurfaceShown("exp.compare")).toBe(experimentsBasic);
      expect(
        experimentSurfaceOf({ prototype: false, basic: experimentsBasic }),
      ).toBe(experimentsBasic ? "dsx" : "classic");
      expect(
        experimentSurfaceOf({ prototype: true, basic: experimentsBasic }),
      ).toBe("dsx");
    },
  );

  it.each([false, true])(
    "shows runs across experiments, which its build makes real, with the switch off (basic=%s)",
    (experimentsBasic) => {
      const state = {
        launch: true,
        showUnreleased: false,
        experimentsBasic,
        madeReal: madeRealSurfaceIds(),
      };
      setLaunchOverrideForTest(state);
      expect(madeRealSurfaceIds().has("dataset.rowExtras.runs")).toBe(true);
      expect(isSurfaceShown("dataset.rowExtras.runs")).toBe(true);
    },
  );

  it.each([false, true])(
    "with showUnreleased on, shows every surface and opens their pages (basic=%s)",
    (experimentsBasic) => {
      unreleased.shown = true;
      const state = {
        launch: true,
        showUnreleased: true,
        experimentsBasic,
        madeReal: madeRealSurfaceIds(),
      };
      setLaunchOverrideForTest(state);
      for (const id of [...hidden, ...alwaysShown]) {
        expect(isSurfaceShown(id), id).toBe(true);
      }
      for (const id of ["exp.results.matrix", "exp.compare"]) {
        const surface = LAUNCH_SURFACES.find((entry) => entry.id === id);
        for (const route of surface.entries.routes) {
          expect(launchRedirect({ pathname: route.sample }, state)).toBeNull();
        }
      }
      expect(
        experimentSurfaceOf({
          prototype: false,
          basic: experimentsBasic,
          showUnreleased: true,
        }),
      ).toBe("dsx");
    },
  );

  it("keeps harness and framework identity for old data, and offers harnesses but not frameworks", () => {
    setLaunchOverrideForTest({ launch: false });
    const offered = new Set(allEntries().map((entry) => entry.id));
    for (const entry of [...FRAMEWORKS, ...HARNESSES]) {
      expect(catalogEntry(entry.id)).toBe(entry);
    }
    for (const entry of FRAMEWORKS) {
      expect(isOffered(entry.id)).toBe(false);
      expect(offered.has(entry.id)).toBe(false);
      expect(searchCatalog(entry.name).some((hit) => hit.id === entry.id)).toBe(
        false,
      );
    }
    for (const entry of HARNESSES) {
      expect(isOffered(entry.id)).toBe(true);
      expect(offered.has(entry.id)).toBe(true);
      expect(searchCatalog(entry.name).some((hit) => hit.id === entry.id)).toBe(
        true,
      );
    }
    expect(entriesFor("harness").map((e) => e.id)).toEqual(
      HARNESSES.map((e) => e.id),
    );
    expect(entriesFor("code")).toEqual([]);
    for (const kind of ["rows", "task_suite", "conversations", "scenarios"]) {
      const ids = cardsForKind(kind).map((card) => card.id);
      expect(ids).toContain("harness");
      expect(ids).not.toContain("code");
    }
    expect(searchGlossary("harness").some(({ key }) => key === "harness")).toBe(
      false,
    );
  });

  it("turns on folders and organizing and keeps version fixtures unavailable on the real dataset API", () => {
    setLaunchOverrideForTest({
      launch: true,
      showUnreleased: false,
      madeReal: [],
    });
    for (const key of ["listFolders", "listOrganize"]) {
      expect(datasetCaps(true)[key], key).toBe(true);
    }
    for (const key of [
      "saveVersion",
      "pendingChanges",
      "selectionStatusTags",
    ]) {
      expect(datasetCaps(true)[key], key).toBe(false);
      expect(datasetCaps(false)[key], key).toBe(true);
    }
  });

  it("as shipped, turns on folders and organizing on the real dataset API and keeps version fixtures off", () => {
    unreleased.shown = true;
    setLaunchOverrideForTest({ launch: true, madeReal: [] });
    for (const key of ["listFolders", "listOrganize"]) {
      expect(datasetCaps(true)[key], key).toBe(true);
    }
    for (const key of [
      "saveVersion",
      "pendingChanges",
      "selectionStatusTags",
    ]) {
      expect(datasetCaps(true)[key], key).toBe(false);
      expect(datasetCaps(false)[key], key).toBe(true);
    }
  });

  it("refuses decision listings and unserved connect routes but admits claimed run and machines routes", () => {
    for (const url of [
      "/agentcc/decisions/models/",
      "/model-hub/r4/connect/tokens/",
    ]) {
      expect(absentTemplateOf(url), url).not.toBeNull();
    }
    expect(absentTemplateOf("/model-hub/r4/connect/machines/")).toBeNull();
    expect(absentTemplateOf("/model-hub/datasets/d1/runs/")).toBeNull();
  });

  it("installs the absent-path guard and hides models.decision in shipped launch; bypasses only when showUnreleased is on", () => {
    unreleased.shown = false;
    setLaunchOverrideForTest({
      launch: true,
      showUnreleased: false,
      experimentsBasic: true,
      madeReal: [],
    });
    const useShipped = vi.fn();
    expect(
      installAbsentPathGuard({ interceptors: { request: { use: useShipped } } }),
    ).toBe(true);
    expect(useShipped).toHaveBeenCalledTimes(1);
    expect(isSurfaceShown("models.decision")).toBe(false);

    unreleased.shown = true;
    setLaunchOverrideForTest({
      launch: true,
      showUnreleased: true,
      experimentsBasic: true,
      madeReal: [],
    });
    const use = vi.fn();
    const installed = installAbsentPathGuard({
      interceptors: { request: { use } },
    });
    expect(installed).toBe(false);
    expect(use).not.toHaveBeenCalled();
    expect(isSurfaceShown("models.decision")).toBe(true);
  });
});
