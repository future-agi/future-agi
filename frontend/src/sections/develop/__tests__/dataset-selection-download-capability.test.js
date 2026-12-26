import { afterEach, expect, it, vi } from "vitest";
import { datasetCaps, setRealBackendForTests } from "../realBackendCaps";

vi.mock("src/launch/launchSwitch", () => ({
  isLaunchBuild: () => true,
  launchState: () => ({
    launch: true,
    experimentsBasic: true,
    madeReal: new Set(),
  }),
  surfaceShownIn: () => true,
}));

afterEach(() => setRealBackendForTests(null));

it("offers Download of the selected rows on the real backend", () => {
  expect(datasetCaps(true)).toMatchObject({
    real: true,
    selectionDownload: true,
  });
});

it("offers Download of the selected rows in the prototype", () => {
  expect(datasetCaps(false)).toMatchObject({ selectionDownload: true });
});
