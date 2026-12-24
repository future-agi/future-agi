import { afterEach, expect, it } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { datasetCaps } from "src/sections/develop/realBackendCaps";

afterEach(() => setLaunchOverrideForTest(null));
it("offers the production palette command on a hosted build whatever is claimed", () => {
  for (const madeReal of [
    [],
    ["dataset.addRows"],
    ["dataset.fromProduction"],
  ]) {
    setLaunchOverrideForTest({
      launch: true,
      showUnreleased: false,
      experimentsBasic: false,
      madeReal,
    });
    expect(datasetCaps(true).listFromTracesCommand).toBe(true);
  }
});
