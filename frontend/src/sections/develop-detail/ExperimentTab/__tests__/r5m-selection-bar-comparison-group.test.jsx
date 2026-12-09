import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import SelectionBar from "../SelectionBar";

vi.mock("src/sections/common/Tags/useTags", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentTagging: () => ({}),
  useTags: () => ({}),
}));

const sharedGroupLabel = "Same dataset version, trial plan and evaluators";

function renderSelection(groups) {
  const runs = groups.map((group, i) => ({
    run_id: `run-${i + 1}`,
    experiment_id: `experiment-${i + 1}`,
    label: `#${i + 1}`,
    target_type: "external",
    status: "Completed",
    comparison_group: group,
  }));
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SelectionBar
        selected={runs}
        allRuns={runs}
        datasetId="dataset"
        navigate={vi.fn()}
        onPin={vi.fn()}
        onRerun={vi.fn()}
        onDelete={vi.fn()}
        onCancel={vi.fn()}
      />
    </QueryClientProvider>,
  );
  return within(screen.getByRole("toolbar", { name: "2 runs selected" }));
}

describe("leaderboard selection comparison group", () => {
  it("names the shared comparison setup for two external runs in plain words", () => {
    const bar = renderSelection(["opaque-group-digest", "opaque-group-digest"]);
    expect(bar.getByText(sharedGroupLabel)).toBeVisible();
    expect(bar.queryByText(/opaque-group-digest/)).toBeNull();
  });

  it.each([
    ["unknown", undefined, "group-a"],
    ["unavailable", null, null],
    ["different", "group-a", "group-b"],
  ])("does not claim a shared comparison setup when it is %s", (_, a, b) => {
    const bar = renderSelection([a, b]);
    expect(bar.queryByText(sharedGroupLabel)).toBeNull();
  });
});
