// Row 24 (r5I): the Selection bar's Compare hint said "in the Summary" for
// every tab that wasn't the Matrix, so 2 runs of one kind that open the
// Data tab were promised the Summary. The hint now names the tab Compare
// really opens (compareOpeningTab): Data, Matrix or Summary.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import axios from "src/utils/axios";
import SelectionBar from "../SelectionBar";

const run = (n, group, created, extra = {}) => ({
  run_id: `r${n}`,
  label: `#${n}`,
  experiment_id: "e1",
  status: "Completed",
  listed: true,
  created_at: `2026-11-2${created}T10:00:00Z`,
  comparison_group: group,
  dataset_version: { id: "snapshot", number: 1 },
  trials: 1,
  progress: { done: 10, total: 10 },
  success_rate: { passed: 8, total: 10 },
  ...extra,
});

// lb-seed: #1 and #2 score two evaluators; #3, #4 and #5 score three.
const R1 = run(1, "two-evals", 1);
const R2 = run(2, "two-evals", 2);
const R3 = run(3, "three-evals", 3);
const R4 = run(4, "three-evals", 4);
const R5 = run(5, "three-evals", 5);
const ALL = [R5, R4, R3, R2, R1];

const tabOf = (url) => url.match(/\/compare\/([^?]+)\?/)[1];

describe("Selection bar: the Compare hint names the tab Compare opens", () => {
  let client;
  beforeEach(() => {
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    vi.spyOn(axios, "get").mockImplementation(() =>
      Promise.resolve({ data: { result: {} } }),
    );
  });
  afterEach(() => {
    cleanup();
    client.clear();
    vi.restoreAllMocks();
  });

  const bar = (selected, baselineId, navigate = vi.fn()) =>
    render(
      <QueryClientProvider client={client}>
        <SelectionBar
          selected={selected}
          allRuns={ALL}
          datasetId="DS"
          baselineId={baselineId}
          navigate={navigate}
          onPin={vi.fn()}
          onRerun={vi.fn()}
          onDelete={vi.fn()}
          onCancel={vi.fn()}
        />
      </QueryClientProvider>,
    );

  const hintAndTab = async (
    selected,
    baselineId,
    name = /Compare (\d runs|with baseline)/,
  ) => {
    const navigate = vi.fn();
    bar(selected, baselineId, navigate);
    const button = screen.getByRole("button", { name });
    fireEvent.mouseOver(button.parentElement);
    const hint = (await screen.findByRole("tooltip")).textContent;
    fireEvent.click(button);
    return { hint, tab: tabOf(navigate.mock.calls[0][0]) };
  };

  it("names Data when 2 runs that line up open the Data tab", async () => {
    const { hint, tab } = await hintAndTab([R3, R4], "r3");
    expect(tab).toBe("data");
    expect(hint).toBe("The selected runs row by row, in Data  ·  C");
  });

  it("names Data when one run against the baseline opens the Data tab", async () => {
    const { hint, tab } = await hintAndTab([R4], "r3");
    expect(tab).toBe("data");
    expect(hint).toBe("This run vs the baseline, row by row, in Data  ·  C");
  });

  it("names the Summary when 2 runs set up differently open the Summary", async () => {
    const { hint, tab } = await hintAndTab([R1, R3], "r1");
    expect(tab).toBe("summary");
    expect(hint).toBe("How the selected runs score, in the Summary  ·  C");
  });

  it("names the Summary when one run against the baseline opens the Summary", async () => {
    const { hint, tab } = await hintAndTab([R4], "r1");
    expect(tab).toBe("summary");
    expect(hint).toBe("This run vs the baseline, in the Summary  ·  C");
  });

  it("names the Matrix when 3 runs that line up open the Matrix", async () => {
    const { hint, tab } = await hintAndTab([R3, R4, R5], "r3");
    expect(tab).toBe("matrix");
    expect(hint).toBe("Every task, every try, in the Matrix  ·  C");
  });

  it("names the Matrix when 3 mixed runs open the Matrix", async () => {
    const { hint, tab } = await hintAndTab(
      [R1, R4, R3],
      "r3",
      "Compare 2 of 3 runs C",
    );
    expect(tab).toBe("matrix");
    expect(hint).toMatch(/in the Matrix/);
    expect(hint).not.toMatch(/Summary|Data/);
  });

  it("names the Summary when 3 mixed runs can't share the Matrix", async () => {
    const { hint, tab } = await hintAndTab([R1, R4, R3], "r1");
    expect(tab).toBe("summary");
    expect(hint).toBe("How the selected runs score, in the Summary  ·  C");
  });
});
