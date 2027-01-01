import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { MADE_REAL, madeRealSurfaceIds } from "src/launch/madeReal";
import {
  setLaunchOverrideForTest,
  surfaceShownIn,
} from "src/launch/launchSwitch";
import { sanitizeLaunchSearch } from "src/launch/launchSearch";

const PILLS = "dataset.filtersSystem.pills";
const state = (claimed) => ({
  launch: true,
  experimentsBasic: false,
  madeReal: new Set(claimed ? [PILLS] : []),
});

// The gates read the show-unreleased switch from the override; these cases
// check what a launch build hides with the switch off.
beforeEach(() => setLaunchOverrideForTest({ showUnreleased: false }));
afterEach(() => setLaunchOverrideForTest(null));

describe("failed-filter capability isolation", () => {
  it("registers the proven pill in the grid slot", () => {
    expect(MADE_REAL.GRID).toContain(PILLS);
    expect(
      surfaceShownIn(PILLS, {
        ...state(false),
        madeReal: madeRealSurfaceIds(),
      }),
    ).toBe(true);
  });

  it("shows pills, expressions, versions, splits and saved views, claimed or not", () => {
    for (const claimed of [false, true])
      for (const id of [
        PILLS,
        "dataset.filtersSystem.expressions",
        "dataset.versions",
        "dataset.splits",
        "dataset.savedViews",
      ])
        expect(surfaceShownIn(id, state(claimed)), id).toBe(true);
  });

  it("keeps a link's filters with every parameter, claimed or not", () => {
    const query =
      "?failed=1&fevals=quality&expr=value&splits=training&version=1";
    const path = "/dashboard/develop/filter-dataset";
    expect(sanitizeLaunchSearch(query, path, state(true)).search).toBe(query);
    expect(sanitizeLaunchSearch(query, path, state(false)).search).toBe(query);
  });
});
