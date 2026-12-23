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
  it("is not claimed: the latest table read ignores the filter", () => {
    expect(MADE_REAL.GRID).not.toContain(PILLS);
    expect(
      surfaceShownIn(PILLS, {
        ...state(false),
        madeReal: madeRealSurfaceIds(),
      }),
    ).toBe(false);
  });

  it("its claim shows the pills alone; versions and saved views need none", () => {
    for (const claimed of [false, true]) {
      expect(surfaceShownIn(PILLS, state(claimed))).toBe(claimed);
      for (const id of [
        "dataset.filtersSystem.expressions",
        "dataset.splits",
      ])
        expect(surfaceShownIn(id, state(claimed)), id).toBe(false);
      for (const id of ["dataset.versions", "dataset.savedViews"])
        expect(surfaceShownIn(id, state(claimed)), id).toBe(true);
    }
  });

  it("keeps the failed-filter link keys only with the claim", () => {
    const query =
      "?failed=1&fevals=quality&expr=value&splits=training&version=1";
    const path = "/dashboard/develop/filter-dataset";
    expect(sanitizeLaunchSearch(query, path, state(true)).search).toBe(
      "?failed=1&fevals=quality&version=1",
    );
    expect(sanitizeLaunchSearch(query, path, state(false)).search).toBe(
      "?version=1",
    );
  });
});
