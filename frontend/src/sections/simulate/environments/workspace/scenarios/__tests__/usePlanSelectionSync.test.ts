import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { resolveScenarioSelection } from "src/api/simulate-environments/scenarioSelection";

import usePlanSelectionSync from "../usePlanSelectionSync";

// The table's rows: [scenario key, row id].
const ROWS = [
  ["kA", "rA"],
  ["kB", "rB"],
];
vi.mock("src/api/simulate-environments/scenarioSelection", () => ({
  resolveScenarioSelection: vi.fn(
    async (
      envId: string,
      {
        pick,
      }: { pick: (row: { scenario_key: string; id: string }) => unknown },
    ) => ROWS.map(([scenario_key, id]) => pick({ scenario_key, id })),
  ),
  runnableScenarioKey: (row: { scenario_key: string }) => row.scenario_key,
}));

const setup = (props: Partial<Parameters<typeof usePlanSelectionSync>[0]>) => {
  const selection = {
    mode: "include",
    idList: [],
    replace: vi.fn(),
    replaceAll: vi.fn(),
    quietRef: { current: false },
  };
  const onPlanKeysChange = vi.fn();
  const base = {
    envId: "env-1",
    selection,
    selectionSig: "include:0:",
    planOpen: true,
    planKeys: undefined,
    onPlanKeysChange,
    ...props,
  };
  const view = renderHook((p) => usePlanSelectionSync(p), {
    initialProps: base,
  });
  // The table's pick changes as the user ticks rows.
  const tick = (mode: string, idList: string[]) =>
    view.rerender({
      ...base,
      selection: { ...selection, mode, idList },
      selectionSig: `${mode}:${idList.length}:${idList.join(",")}`,
    });
  return { ...view, base, selection, onPlanKeysChange, tick };
};

describe("usePlanSelectionSync: the scenarios table and the run plan as one pick", () => {
  beforeEach(() => vi.clearAllMocks());

  it("ticks the table rows of the plan's keys, and keeps a key the table lacks in the plan when the table changes", async () => {
    const { selection, onPlanKeysChange, tick } = setup({
      planKeys: ["kA", "kZ"],
    });
    await waitFor(() => expect(selection.replace).toHaveBeenCalledWith(["rA"]));
    expect(onPlanKeysChange).not.toHaveBeenCalled();
    tick("include", ["rA", "rB"]);
    await waitFor(() =>
      expect(onPlanKeysChange).toHaveBeenCalledWith(
        ["kA", "kB", "kZ"],
        undefined,
      ),
    );
  });

  it("passes every scenario but some both ways, and reads the table's rows once while the plan is open", async () => {
    const { selection, onPlanKeysChange, tick } = setup({
      planExclude: ["kB"],
    });
    await waitFor(() =>
      expect(selection.replaceAll).toHaveBeenCalledWith(["rB"]),
    );
    tick("all", ["rA"]);
    await waitFor(() =>
      expect(onPlanKeysChange).toHaveBeenCalledWith(undefined, ["kA"]),
    );
    expect(resolveScenarioSelection).toHaveBeenCalledTimes(1);
  });

  it("leaves the table alone when the plan opens on everything, and takes it back to every row when the plan returns to everything", async () => {
    const { rerender, base, selection } = setup({ planExclude: [] });
    await new Promise((done) => setTimeout(done, 400));
    expect(selection.replaceAll).not.toHaveBeenCalled();
    rerender({ ...base, planExclude: ["kB"] });
    await waitFor(() =>
      expect(selection.replaceAll).toHaveBeenCalledWith(["rB"]),
    );
    rerender({ ...base, planExclude: [] });
    await waitFor(() =>
      expect(selection.replaceAll).toHaveBeenLastCalledWith([]),
    );
  });

  it("keeps the plan's pick when a search clears the table, and gives it back to the table when the search ends", async () => {
    const { rerender, base, selection, onPlanKeysChange } = setup({
      planExclude: ["kB"],
    });
    await waitFor(() =>
      expect(selection.replaceAll).toHaveBeenCalledWith(["rB"]),
    );
    // The table now shows the plan's pick, then a search clears it.
    rerender({
      ...base,
      selection: { ...selection, mode: "all", idList: ["rB"] },
      selectionSig: "all:1:rB",
    });
    await new Promise((done) => setTimeout(done, 400));
    const cleared = { ...selection, quietRef: { current: true } };
    rerender({
      ...base,
      selection: cleared,
      selectionSig: "include:0:",
      filtered: true,
    });
    await new Promise((done) => setTimeout(done, 400));
    expect(onPlanKeysChange).not.toHaveBeenCalled();
    selection.replaceAll.mockClear();
    rerender({
      ...base,
      selection: cleared,
      selectionSig: "include:0:",
      filtered: false,
    });
    await waitFor(() =>
      expect(selection.replaceAll).toHaveBeenCalledWith(["rB"]),
    );
  });
});
