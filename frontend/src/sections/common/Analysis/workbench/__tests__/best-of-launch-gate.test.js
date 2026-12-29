// The workbench's Best of N tab is a result door: in a launch build it needs
// a walked claim of exp.results.bestOf, even when unreleased visibility is on.
import { afterEach, describe, expect, it } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { exploreTabs, readExploreTab } from "../workbenchModel";

const launch = (claimed, showUnreleased = true) =>
  setLaunchOverrideForTest({
    launch: true,
    experimentsBasic: true,
    showUnreleased,
    madeReal: new Set(claimed ? ["exp.results.bestOf"] : []),
  });
const all = () => true;
const keys = (has = all) => exploreTabs(has).map((t) => t.key);

afterEach(() => setLaunchOverrideForTest(null));

describe("Best of N tab launch gate", () => {
  it("is absent in a launch build without a claim, even with unreleased on", () => {
    launch(false, true);
    expect(keys()).not.toContain("best_of");
    launch(false, false);
    expect(keys()).not.toContain("best_of");
  });

  it("keeps the other tabs without a claim", () => {
    launch(false);
    expect(keys()).toEqual([
      "pivot",
      "board",
      "config",
      "run_metrics",
      "classification",
    ]);
  });

  it("falls back to the pivot tab when the URL names the refused tab", () => {
    launch(false);
    const tabs = exploreTabs(all);
    expect(readExploreTab(new URLSearchParams("wbtab=best_of"), tabs)).toBe(
      "pivot",
    );
  });

  it("is shown in a launch build once exp.results.bestOf is claimed", () => {
    launch(true);
    expect(keys()).toContain("best_of");
  });

  it("still needs its W5 path when claimed", () => {
    launch(true);
    expect(keys((name) => name !== "bestOf")).not.toContain("best_of");
  });

  it("is shown outside a launch build", () => {
    setLaunchOverrideForTest({ launch: false });
    expect(keys()).toContain("best_of");
  });
});
