import { afterEach, expect, it } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { datasetCaps } from "src/sections/develop/realBackendCaps";

afterEach(() => setLaunchOverrideForTest(null));
it("offers the production palette command only with its own claim", () => {
  for (const [madeReal, expected] of [
    [[], false],
    [["dataset.addRows"], false],
    [["dataset.fromProduction"], true],
  ]) {
    setLaunchOverrideForTest({
      launch: true,
      showUnreleased: false,
      experimentsBasic: false,
      madeReal,
    });
    expect(datasetCaps(true).listFromTracesCommand).toBe(expected);
  }
});
