import { afterEach, describe, expect, it } from "vitest";
import { shortcutShownIn } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";
import {
  SURFACES,
  actionForEvent,
  actionsForEvent,
  shortcutRows,
} from "../keymap";
import { setLaunchVisibilityProvider } from "../launchVisibility";

const press = (key, mods = {}) => ({
  key,
  metaKey: false,
  ctrlKey: false,
  altKey: false,
  shiftKey: false,
  ...mods,
});
const actionsOf = (surface) => shortcutRows(surface).map((r) => r.action);

describe("keymap launch visibility filtering", () => {
  afterEach(() => {
    setLaunchVisibilityProvider(null);
  });

  it("works on every page of a release build that binds keys", () => {
    expect(SURFACES.filter((s) => !actionsOf(s).length)).toEqual([
      // No screen of a release build binds these.
      "leaderboard",
      "summary",
      "experiments",
    ]);
    expect(actionsOf("grid")).toContain("history");
    expect(actionsOf("row")).toEqual(
      expect.arrayContaining(["tab", "splits", "saveVersion"]),
    );
    expect(actionForEvent(press("h"), "grid")).toBe("history");
    expect(actionForEvent(press("2"), "row")).toBe("tab");
    expect(actionForEvent(press("s"), "row")).toBe("splits");
    expect(actionForEvent(press("s", { metaKey: true }), "row")).toBe(
      "saveVersion",
    );
    expect(actionForEvent(press("j"), "results")).toBe("next");
    expect(actionForEvent(press("d"), "drawer")).toBe("diff");
    expect(actionForEvent(press("b"), "matrix")).toBe("makeBaseline");
    expect(actionsForEvent(press("Enter"), "leaderboard")).toEqual([]);
    expect(actionForEvent(press("g"), "paths")).toBe("graphView");
    expect(actionForEvent(press("n"), "taskCompare")).toBe("nextDiff");
  });

  it("agrees with the launch switch on which pages have keys", () => {
    const state = {
      launch: true,
      experimentsBasic: true,
      madeReal: madeRealSurfaceIds(),
    };
    SURFACES.forEach((surface) =>
      actionsOf(surface).forEach((action) =>
        expect(
          shortcutShownIn(surface, action, state),
          `${surface}:${action}`,
        ).toBe(true),
      ),
    );
  });

  it("neither lists nor fires the keys no screen handles", () => {
    ["peek", "filter", "columns", "copyOutput", "openSideBySide"].forEach((a) =>
      expect(actionsOf("results"), a).not.toContain(a),
    );
    ["submit", "pickLeft", "pickTie", "pickRight", "peek"].forEach((a) =>
      expect(actionsOf("drawer"), a).not.toContain(a),
    );
    expect(actionsOf("paths")).not.toContain("inspectNode");
    expect(actionsForEvent(press("i"), "paths")).toEqual([]);
    // Shift+J is then the plain J again: the next row.
    const shiftJ = press("J", { shiftKey: true });
    expect(actionForEvent(shiftJ, "drawer")).toBe("next");
    expect(actionsForEvent(shiftJ, "results")).toEqual(["next"]);
  });

  it("a hidden key is not listed and does not fire", () => {
    setLaunchVisibilityProvider({
      isLaunchBuild: () => true,
      isShortcutShown: (surface, action) =>
        !(surface === "grid" && action === "next"),
    });
    expect(actionsOf("grid")).not.toContain("next");
    expect(actionForEvent(press("j"), "grid")).not.toBe("next");
    expect(actionsForEvent(press("j"), "grid")).not.toContain("next");
  });

  it("exposes shortcuts when visibility allows them", () => {
    setLaunchVisibilityProvider({
      isLaunchBuild: () => false,
      isShortcutShown: () => true,
    });
    expect(actionsOf("grid")).toContain("next");
    expect(actionForEvent(press("j"), "grid")).toBe("next");
  });
});
