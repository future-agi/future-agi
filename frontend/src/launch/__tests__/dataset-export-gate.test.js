import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";
import { SURFACE_BY_ID } from "../launchSurfaces";
import { REAL_ROW_ACTIONS } from "src/sections/develop/realBackendCaps";

const read = (file) =>
  readFileSync(resolve(process.cwd(), "src", file), "utf8");

describe("dataset.export surface gate and list row menu wiring", () => {
  it("documents the active export gate instead of NONE YET", () => {
    const surface = SURFACE_BY_ID["dataset.export"];
    expect(surface).toBeDefined();
    expect(surface.gate).not.toMatch(/NONE YET/i);
    expect(surface.gate).toContain("ExportDialog.jsx");
    expect(surface.gate).toContain("REAL_ROW_ACTIONS");
  });

  it("reads dataset.export in ExportDialog and exposes download in list row actions", () => {
    const exportDialog = read("sections/common/export/ExportDialog.jsx");
    expect(exportDialog).toContain('isSurfaceShown("dataset.export")');

    expect(REAL_ROW_ACTIONS).toContain("download");

    const listCells = read("sections/develop/DatasetListCells.jsx");
    expect(listCells).toContain('label: "Download…"');
    expect(listCells).toContain("run: actions.download");
  });
});
