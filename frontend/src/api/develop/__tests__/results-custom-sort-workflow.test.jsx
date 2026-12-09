import React, { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: {
    develop: {
      datasetRuns: {
        results: (id) => `/model-hub/datasets/${id}/results/`,
      },
    },
  },
}));

import { runResultsParams, useRunResults } from "../run-results";
import { resultsSortOffered } from "../results-shows";
import {
  sortFitsView,
  sortForView,
  splitSort,
} from "src/sections/experiment-detail/results/sortModel";
import { customGroupMenuItems } from "src/sections/common/CustomColumns/resultsCustomColumns";

const DATASET = "0b5b7b9e-2222-4c8f-9a8e-0e2f8d1d2c3a";
const RUN = "7b2a1d63-3333-4e8f-9cab-2a4bab3f4e5c";
const BASELINE = "9d4c3f85-5555-40ab-9ecd-4c6dcd5b6a7e";
const OTHER = "ae5d4096-6666-41bc-8fde-5d7ede6c7b8f";
const COLUMN = "8c3b2e74-4444-4f9a-8dbc-3b5cbc4a5f6d";
const DEF = { id: COLUMN, name: "elapsed", applies_to: "run" };
const VIEW = { runIds: [RUN], baselineId: "none", pills: [] };
const sortOf = (direction) => `custom:${COLUMN}:${RUN}:${direction}`;
let client;

function ResultsWorkflow() {
  const [requested, setSort] = useState("order");
  const [runIds, setRunIds] = useState([BASELINE, RUN]);
  const view = { ...VIEW, runIds, baselineId: BASELINE };
  const sort = sortForView(requested, view);
  const { data } = useRunResults(DATASET, { ...view, sort });
  const items = customGroupMenuItems(
    { custom: DEF, runIds: [RUN], runLabels: { [RUN]: "Candidate" } },
    { sortBy: setSort, firstCandidate: RUN },
  );
  return (
    <>
      {items.map((item) => (
        <button
          key={item.label}
          onClick={item.onClick}
          disabled={item.disabled}
        >
          {item.label}
        </button>
      ))}
      <button onClick={() => setRunIds([BASELINE])}>Remove candidate</button>
      <button onClick={() => setRunIds([BASELINE, RUN])}>
        Restore candidate
      </button>
      <output data-testid="requested-sort">{requested}</output>
      <output data-testid="active-sort">{sort}</output>
      <output data-testid="result-order">
        {(data?.rows ?? []).map((row) => row.example_id).join(",")}
      </output>
    </>
  );
}

beforeEach(() => {
  setLaunchOverrideForTest({ launch: true });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  get.mockReset();
  get.mockImplementation(async (_url, { params }) => {
    const ids =
      params.sort === sortOf("asc") ? ["low", "high"] : ["high", "low"];
    return {
      data: {
        status: true,
        result: {
          total: 2,
          rows: ids.map((example_id) => ({ example_id })),
          summary: { runs: [], custom_columns: [DEF] },
          pagination: {
            page: 0,
            page_size: 1000,
            total: 2,
            has_more: false,
            next: null,
          },
          scope: {
            population: 2,
            complete: true,
            selection_id: params.sort ?? "order",
          },
        },
      },
    };
  });
});

afterEach(() => {
  client.clear();
  setLaunchOverrideForTest(null);
});

describe("Retained-column sorting in a launch build", () => {
  it("sends menu selections and keeps the returned row order", async () => {
    render(
      <QueryClientProvider client={client}>
        <ResultsWorkflow />
      </QueryClientProvider>,
    );
    await waitFor(() =>
      expect(screen.getByTestId("result-order").textContent).toBe("high,low"),
    );
    for (const [direction, order] of [
      ["ascending", "low,high"],
      ["descending", "high,low"],
    ]) {
      fireEvent.click(
        screen.getByRole("button", { name: `Sort ${direction} · Candidate` }),
      );
      const sort = sortOf(direction === "ascending" ? "asc" : "desc");
      await waitFor(() =>
        expect(get.mock.calls.at(-1)[1].params.sort).toBe(sort),
      );
      await waitFor(() =>
        expect(screen.getByTestId("result-order").textContent).toBe(order),
      );
      expect(get.mock.calls.at(-1)[0]).toBe(
        `/model-hub/datasets/${DATASET}/results/`,
      );
    }
  });

  it("falls back when its run is removed and restores the retained sort", async () => {
    render(
      <QueryClientProvider client={client}>
        <ResultsWorkflow />
      </QueryClientProvider>,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Sort ascending · Candidate" }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("result-order").textContent).toBe("low,high"),
    );
    expect(get.mock.calls.at(-1)[1].params.sort).toBe(sortOf("asc"));
    fireEvent.click(screen.getByRole("button", { name: "Remove candidate" }));
    await waitFor(() =>
      expect(get.mock.calls.at(-1)[1].params.runs).toBe(BASELINE),
    );
    expect(get.mock.calls.at(-1)[1].params.sort).toBeUndefined();
    expect(screen.getByTestId("active-sort").textContent).toBe("order");
    expect(screen.getByTestId("requested-sort").textContent).toBe(
      sortOf("asc"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("result-order").textContent).toBe("high,low"),
    );
    fireEvent.click(screen.getByRole("button", { name: "Restore candidate" }));
    await waitFor(() =>
      expect(get.mock.calls.at(-1)[1].params.runs).toBe(`${BASELINE},${RUN}`),
    );
    expect(get.mock.calls.at(-1)[1].params.sort).toBe(sortOf("asc"));
    expect(screen.getByTestId("active-sort").textContent).toBe(sortOf("asc"));
    await waitFor(() =>
      expect(screen.getByTestId("result-order").textContent).toBe("low,high"),
    );
  });

  it("parses the column and target and uses the comparison fallback", () => {
    const sort = sortOf("desc");
    expect(splitSort(sort)).toEqual({
      kind: "custom",
      column: COLUMN,
      run: RUN,
      dir: "desc",
    });
    expect(sortFitsView(sort, VIEW)).toBe(true);
    const view = { runIds: [BASELINE, OTHER], baselineId: BASELINE };
    expect(sortFitsView(sort, view)).toBe(false);
    expect(sortForView(sort, view)).toBe("regressed");
    expect(sortForView(sort, { ...view, runIds: [...view.runIds, RUN] })).toBe(
      sort,
    );
  });

  it.each(["asc", "desc"])("offers row-scoped %s sorts too", (direction) => {
    const sort = `custom:${COLUMN}:row:${direction}`;
    expect(resultsSortOffered(sort)).toBe(true);
    expect(splitSort(sort)).toEqual({
      kind: "custom",
      column: COLUMN,
      run: "row",
      dir: direction,
    });
    expect(sortFitsView(sort, { runIds: [BASELINE] })).toBe(true);
    expect(sortForView(sort, { runIds: [BASELINE] })).toBe(sort);
    expect(runResultsParams({ ...VIEW, sort }).sort).toBe(sort);
  });

  it.each([
    `custom:${COLUMN}:${RUN}`,
    `custom:${COLUMN}:${RUN}:up`,
    `custom:${COLUMN}:${RUN}:asc:extra`,
    `custom::${RUN}:asc`,
    `custom:not-a-uuid:${RUN}:asc`,
    `custom:${COLUMN}:not-a-run:asc`,
  ])("does not send malformed sort %s", (sort) => {
    expect(resultsSortOffered(sort)).toBe(false);
    expect(sortFitsView(sort, VIEW)).toBe(false);
    expect(sortForView(sort, VIEW)).toBe("order");
    expect(runResultsParams({ ...VIEW, sort }).sort).toBeUndefined();
  });
});
