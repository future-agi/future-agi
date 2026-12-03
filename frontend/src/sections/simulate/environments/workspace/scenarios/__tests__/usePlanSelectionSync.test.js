import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";

import usePlanSelectionSync from "../usePlanSelectionSync";

// The table's rows: [scenario key, row id].
const ROWS = [
  ["k1", "r1"],
  ["k2", "r2"],
];
vi.mock("src/api/simulate-environments/scenarioSelection", () => ({
  resolveScenarioSelection: vi.fn(async (envId, { pick }) =>
    ROWS.map(([scenario_key, id]) => pick({ scenario_key, id })),
  ),
}));

const setup = (props) => {
  const selection = { replace: vi.fn(), replaceAll: vi.fn() };
  const onPlanKeysChange = vi.fn();
  const view = renderHook((p) => usePlanSelectionSync(p), {
    initialProps: {
      envId: "env-1",
      selection,
      selectionSig: "include:0:",
      resolveKeys: vi.fn(async () => ({ keys: [] })),
      planOpen: true,
      planKeys: undefined,
      onPlanKeysChange,
      ...props,
    },
  });
  return { ...view, selection, onPlanKeysChange };
};

describe("usePlanSelectionSync: the scenarios table and the run plan as one pick", () => {
  beforeEach(() => vi.clearAllMocks());

  it("ticks the table rows of the plan's keys, and leaves a key the table lacks to the plan", async () => {
    const { selection, onPlanKeysChange } = setup({ planKeys: ["k2", "k9"] });
    await waitFor(() => expect(selection.replace).toHaveBeenCalledWith(["r2"]));
    expect(onPlanKeysChange).not.toHaveBeenCalled();
  });

  it("sends the table's new pick to the plan, but not the plan's own pick back", async () => {
    const { rerender, selection, onPlanKeysChange } = setup({
      planKeys: ["k1"],
    });
    await waitFor(() => expect(selection.replace).toHaveBeenCalledWith(["r1"]));
    const base = {
      envId: "env-1",
      selection,
      planOpen: true,
      planKeys: ["k1"],
      onPlanKeysChange,
    };
    // The table now shows the plan's pick: no echo.
    rerender({
      ...base,
      selectionSig: "include:1:r1",
      resolveKeys: async () => ({ keys: ["k1"] }),
    });
    // The user ticks another row in the table.
    rerender({
      ...base,
      selectionSig: "include:2:r1,r2",
      resolveKeys: async () => ({ keys: ["k1", "k2"] }),
    });
    await waitFor(() => expect(onPlanKeysChange).toHaveBeenCalledTimes(1));
    expect(onPlanKeysChange).toHaveBeenCalledWith(["k1", "k2"], undefined);
  });

  it("leaves the table alone when the plan opens on everything, and takes it back to every row when the plan returns to everything", async () => {
    const { rerender, selection } = setup({ planExclude: [] });
    await new Promise((done) => setTimeout(done, 20));
    expect(selection.replaceAll).not.toHaveBeenCalled();
    const base = {
      envId: "env-1",
      selection,
      planOpen: true,
      onPlanKeysChange: vi.fn(),
      selectionSig: "include:0:",
    };
    rerender({
      ...base,
      planExclude: ["k2"],
      resolveKeys: async () => ({ keys: [] }),
    });
    await waitFor(() =>
      expect(selection.replaceAll).toHaveBeenCalledWith(["r2"]),
    );
    // The left-out one ticked again in the plan: the table follows, every row ticked.
    rerender({
      ...base,
      planExclude: [],
      resolveKeys: async () => ({ keys: [] }),
    });
    await waitFor(() =>
      expect(selection.replaceAll).toHaveBeenLastCalledWith([]),
    );
  });

  it("passes every scenario but some both ways: the table all but those rows, the plan all but those keys", async () => {
    const { rerender, selection, onPlanKeysChange } = setup({
      planExclude: ["k2"],
    });
    await waitFor(() =>
      expect(selection.replaceAll).toHaveBeenCalledWith(["r2"]),
    );
    rerender({
      envId: "env-1",
      selection,
      planOpen: true,
      planExclude: ["k2"],
      onPlanKeysChange,
      selectionSig: "all:0:r1,r2",
      resolveKeys: async () => ({ keys: undefined, exclude: ["k1", "k2"] }),
    });
    await waitFor(() =>
      expect(onPlanKeysChange).toHaveBeenCalledWith(undefined, ["k1", "k2"]),
    );
  });
});
