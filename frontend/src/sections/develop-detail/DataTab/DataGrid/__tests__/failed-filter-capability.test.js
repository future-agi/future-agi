import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { MADE_REAL, madeRealSurfaceIds } from "src/launch/madeReal";
import {
  setLaunchOverrideForTest,
  surfaceShownIn,
} from "src/launch/launchSwitch";
import { sanitizeLaunchSearch } from "src/launch/launchSearch";

const state = (claimed) => ({
  launch: true,
  experimentsBasic: false,
  madeReal: new Set(claimed ? ["dataset.filtersSystem.pills"] : []),
});

// The gates read the show-unreleased switch from the override; these cases
// check what a launch build hides with the switch off.
beforeEach(() => setLaunchOverrideForTest({ showUnreleased: false }));
afterEach(() => setLaunchOverrideForTest(null));

describe("failed-filter capability isolation", () => {
  it("registers the proven pill in the grid slot", () => {
    expect(MADE_REAL.GRID).toContain("dataset.filtersSystem.pills");
    expect(
      surfaceShownIn("dataset.filtersSystem.pills", {
        ...state(false),
        madeReal: madeRealSurfaceIds(),
      }),
    ).toBe(true);
  });

  it("shows expressions, versions, splits and saved views with or without the claim", () => {
    for (const claimed of [false, true]) {
      for (const id of [
        "dataset.filtersSystem.pills",
        "dataset.filtersSystem.expressions",
        "dataset.versions",
        "dataset.splits",
        "dataset.savedViews",
      ]) {
        expect(surfaceShownIn(id, state(claimed)), id).toBe(true);
      }
    }
  });

  it("retains failed-filter links with every parameter, with or without the claim", () => {
    const query =
      "?failed=1&fevals=quality&expr=value&splits=training&version=1";
    const path = "/dashboard/develop/filter-dataset";
    expect(sanitizeLaunchSearch(query, path, state(true)).search).toBe(query);
    expect(sanitizeLaunchSearch(query, path, state(false)).search).toBe(query);
  });
});
