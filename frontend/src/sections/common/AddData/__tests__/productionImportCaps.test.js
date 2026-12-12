import { afterEach, expect, it } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { datasetCaps } from "src/sections/develop/realBackendCaps";

afterEach(() => setLaunchOverrideForTest(null));
it("offers the production palette command as a shipped part whatever capabilities are claimed", () => {
  for (const [madeReal, expected] of [
    [[], true],
    [["dataset.addRows"], true],
    [["dataset.fromProduction"], true],
  ]) {
    setLaunchOverrideForTest({
      launch: true,
      // The part ships shown, so the released-only set still offers it.
      showUnreleased: false,
      experimentsBasic: false,
      madeReal,
    });
    expect(datasetCaps(true).listFromTracesCommand).toBe(expected);
  }
});
