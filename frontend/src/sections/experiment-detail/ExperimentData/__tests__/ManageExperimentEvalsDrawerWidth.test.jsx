import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const currentDir = path.dirname(fileURLToPath(import.meta.url));

describe("OME-1755 eval drawer responsive DS widths", () => {
  it("ManageExperimentEvalsDrawer does not hard-code 31vw or 400px minWidth and caps at 100vw", () => {
    const src = fs.readFileSync(
      path.resolve(currentDir, "../ManageExperimentEvalsDrawer.jsx"),
      "utf-8",
    );
    expect(src).not.toContain("31vw");
    expect(src).not.toContain('minWidth: "400px"');
    expect(src).toContain('maxWidth: "100vw"');
    expect(src).toContain("sm: 640");
  });

  it("EvalPickerDrawer replaces 90vw with DS 960 preset capped at 100vw", () => {
    const src = fs.readFileSync(
      path.resolve(currentDir, "../../../common/EvalPicker/EvalPickerDrawer.jsx"),
      "utf-8",
    );
    expect(src).not.toContain('"90vw"');
    expect(src).toContain('maxWidth: "100vw"');
    expect(src).toContain("md: 960");
  });
});
