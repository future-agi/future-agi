import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { afterEach, describe, expect, it } from "vitest";
import { SURFACE_BY_ID } from "../launchSurfaces";
import { setLaunchOverrideForTest } from "../launchSwitch";
import { correctionsEnabled } from "src/sections/develop-detail/Review/correctionsGate";

const read = (file) =>
  readFileSync(resolve(process.cwd(), "src", file), "utf8");

afterEach(() => setLaunchOverrideForTest(null));

describe("dataset.collab.corrections gate and Review wiring", () => {
  it("documents the active Review corrections gate instead of NONE YET", () => {
    const surface = SURFACE_BY_ID["dataset.collab.corrections"];
    expect(surface).toBeDefined();
    expect(surface.gate).not.toMatch(/NONE YET/i);
    expect(surface.gate).toContain("correctionsGate.js");
    expect(surface.gate).toContain("CorrectionsBlock.jsx");
    expect(surface.gate).toContain("CorrectionsOption.jsx");
  });

  it("reads dataset.collab.corrections in Review/correctionsGate.js and enforces launch claim rules", () => {
    const gateSource = read("sections/develop-detail/Review/correctionsGate.js");
    expect(gateSource).toContain('"dataset.collab.corrections"');
    expect(
      read("sections/develop-detail/Review/CorrectionsBlock.jsx"),
    ).toContain("correctionsEnabled()");
    expect(
      read("sections/develop-detail/Review/CorrectionsOption.jsx"),
    ).toContain("correctionsEnabled()");

    setLaunchOverrideForTest({
      launch: true,
      showUnreleased: false,
      madeReal: [],
    });
    expect(correctionsEnabled()).toBe(false);

    setLaunchOverrideForTest({
      launch: true,
      showUnreleased: false,
      madeReal: ["dataset.collab.corrections"],
    });
    expect(correctionsEnabled()).toBe(true);

    setLaunchOverrideForTest({
      launch: true,
      showUnreleased: true,
      madeReal: [],
    });
    expect(correctionsEnabled()).toBe(true);

    setLaunchOverrideForTest(null);
    expect(correctionsEnabled()).toBe(true);
  });
});
