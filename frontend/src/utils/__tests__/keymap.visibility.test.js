import { afterEach, describe, expect, it } from "vitest";
import { actionForEvent, actionsForEvent, shortcutRows } from "../keymap";
import { setLaunchVisibilityProvider } from "../launchVisibility";

describe("keymap launch visibility filtering", () => {
  afterEach(() => {
    setLaunchVisibilityProvider(null);
  });

  it("hides unreleased shortcuts from shortcutRows and prevents them from firing", () => {
    // `grid:history` and `leaderboard:*` are hidden in launch builds.
    const gridRows = shortcutRows("grid");
    expect(gridRows.some((r) => r.action === "history")).toBe(false);

    const leaderboardRows = shortcutRows("leaderboard");
    expect(leaderboardRows).toEqual([]);

    // Verify a hidden shortcut does not fire via actionForEvent / actionsForEvent.
    setLaunchVisibilityProvider({
      isLaunchBuild: () => true,
      isShortcutShown: (surface, action) =>
        !(surface === "grid" && action === "next"),
    });
    const jEvent = { key: "j", metaKey: false, ctrlKey: false, altKey: false, shiftKey: false };
    expect(shortcutRows("grid").some((r) => r.action === "next")).toBe(false);
    expect(actionForEvent(jEvent, "grid")).not.toBe("next");
    expect(actionsForEvent(jEvent, "grid")).not.toContain("next");
  });

  it("exposes shortcuts when visibility allows them", () => {
    setLaunchVisibilityProvider({
      isLaunchBuild: () => false,
      isShortcutShown: () => true,
    });
    expect(shortcutRows("grid").some((r) => r.action === "next")).toBe(true);
    const jEvent = { key: "j", metaKey: false, ctrlKey: false, altKey: false, shiftKey: false };
    expect(actionForEvent(jEvent, "grid")).toBe("next");
  });
});
