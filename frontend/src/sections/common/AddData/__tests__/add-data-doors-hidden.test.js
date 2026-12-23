// No layout of this release mounts AddDataSheet, so a hosted build offers no
// door to it: the click would close the drawer or menu and show nothing. Every
// door that can be reached reads the one unclaimed surface.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { sanitizeLaunchSearch } from "src/launch/launchSearch";
import {
  addRowsTiles,
  isSurfaceShown,
  isVerbShown,
  setLaunchOverrideForTest,
} from "src/launch/launchSwitch";
import { addParamAction } from "src/sections/develop-detail/DataTab/dataAccessGate";
import {
  ADD_ROWS_OPTIONS,
  ROW_IMPORT_OPTIONS,
  offeredImportOptions,
} from "src/sections/develop/importOptions";

const src = (file) => readFileSync(resolve(process.cwd(), "src", file), "utf8");
const ids = (options) => options.map((o) => o.id);

beforeEach(() => setLaunchOverrideForTest({ launch: true }));
afterEach(() => setLaunchOverrideForTest(null));

describe("doors to the unmounted Add-data sheet on a hosted build", () => {
  it("offers no From production traces tile", () => {
    expect(isSurfaceShown("dataset.fromProduction")).toBe(false);
    expect(ids(offeredImportOptions())).not.toContain("fromProduction");
    expect(ids(addRowsTiles(ADD_ROWS_OPTIONS))).not.toContain("fromProduction");
    expect(ids(addRowsTiles(ROW_IMPORT_OPTIONS))).not.toContain(
      "fromProduction",
    );
  });

  it("closes the palette command and the ?add=production link", () => {
    expect(isVerbShown("datasets.fromTraces")).toBe(false);
    expect(
      sanitizeLaunchSearch(
        "?tab=data&add=production",
        "/dashboard/develop/ds-1",
      ).search,
    ).toBe("?tab=data");
    expect(
      addParamAction({
        addParam: "production",
        datasetId: "ds-1",
        can: { edit: true },
      }),
    ).toBeNull();
  });

  it("keeps the compare menu's Add output to dataset behind the same surface", () => {
    expect(src("sections/task-compare/TaskCompareWorkspace.jsx")).toMatch(
      /\.\.\.\(isSurfaceShown\("dataset\.fromProduction"\)\s*\?\s*\[\s*\{\s*label: "Add output to dataset as expected…"/,
    );
  });

  // Mounting the sheet is what makes the doors real: claim the surface then.
  it("holds while no layout mounts the sheet", () => {
    for (const file of [
      "app.jsx",
      "routes/sections/dashboard.jsx",
      "layouts/dashboard/index.jsx",
      "layouts/dashboard/main.jsx",
      "sections/develop-detail/DataTab/DataTabLayout.jsx",
    ])
      expect(src(file), file).not.toMatch(/AddDataSheet/);
  });
});
