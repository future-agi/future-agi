import { describe, expect, it } from "vitest";
import { applyLockedSplit, runSearch, searchScope } from "../optimizer";

const env = { id: "env-lock", surface: "chat" };
const tasks = Array.from({ length: 20 }, (_, i) => ({
  id: `s${i}`,
  title: `Scenario ${i}`,
  status: i % 3 === 0 ? "passed" : "failed",
  passShare: i % 3 === 0 ? 1 : 0,
}));
const scenarios = tasks.map((t) => ({ id: t.id, title: t.title }));
const test = ["s2", "s5", "s8", "s11", "s14", "s99"];
const train = tasks.map((t) => t.id).filter((id) => !test.includes(id));
const locked = {
  version: "v2",
  at: "2026-01-01T00:00:00Z",
  splits: { train, test },
};

const search = (envState) =>
  runSearch({
    env,
    tasks,
    optimizerId: "protegi",
    config: {},
    seed: "t",
    scope: searchScope({ env, envState, tasks }),
  });

describe("a locked release fixes the split", () => {
  it("never targets a test scenario; held back is the locked test split", () => {
    const r = search({ scenarios, lockedRelease: locked });
    const heldIds = r.heldTasks.map((t) => t.id).sort();
    expect(heldIds).toEqual(test.filter((id) => id !== "s99").sort());
    expect(r.heldMeasured).toBe(heldIds.length);
    const targetIds = r.trainMeasuredTasks.map((t) => t.id);
    expect(targetIds.some((id) => test.includes(id))).toBe(false);
    expect(r.split.kind).toBe("core");
  });

  it("without a lock the seeded deal stands", () => {
    const r = search({ scenarios });
    expect(r.heldMeasured).toBeGreaterThan(0);
    expect(r.heldMeasured).not.toBe(5);
    expect(r.split.locked).toBeUndefined();
    const scope = searchScope({ env, envState: { scenarios }, tasks });
    expect(scope.locked).toBeNull();
    const split = { train: [], held: [] };
    expect(applyLockedSplit(split, scope)).toBe(split);
  });
});
