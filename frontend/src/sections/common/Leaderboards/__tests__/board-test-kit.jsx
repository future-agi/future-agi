// Shared setup for tests that render the whole board page over a mocked API.
import { createElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http } from "./board-http";
import { render } from "src/utils/test-utils";
import { endpoints } from "src/utils/axios";
import LeaderboardBoard from "../LeaderboardBoard";

export const ID = "11111111-1111-4111-8111-111111111111";
export { http };

export const baseBoard = {
  definition: {
    id: ID,
    name: "Release",
    dataset_ids: ["d"],
    columns: [{ key: "eval:acc", label: null }],
    run_filter: "",
    sort: { column: "eval:acc", dir: "desc" },
    updated_at: "2026-01-01T00:00:00Z",
  },
  datasets: [{ id: "d", name: "Alpha" }],
  columns: [
    {
      key: "eval:acc",
      name: "Accuracy",
      output_type: "pass_fail",
      higher_is_better: true,
    },
    {
      key: "ops:latency",
      name: "Latency",
      unit: "ms",
      higher_is_better: false,
    },
  ],
  rows: [
    {
      run_id: "r1",
      label: "#1",
      name: "gpt-4o · concise-v2",
      experiment_id: "e1",
      experiment_name: "Exp",
      dataset_id: "d",
      dataset: "Alpha",
      tags: ["gold"],
      status: "Completed",
      created_at: new Date(Date.now() - 120000).toISOString(),
      rank: 1,
      values: { "eval:acc": 0.9, "ops:latency": 800 },
      n: { "eval:acc": 20, "ops:latency": 20 },
    },
    {
      run_id: "r2",
      label: "#2",
      name: "claude · long",
      experiment_id: null,
      dataset_id: "d",
      dataset: "Alpha",
      tags: [],
      status: "Completed",
      created_at: new Date(Date.now() - 3600000).toISOString(),
      rank: 2,
      values: { "eval:acc": 0.5, "ops:latency": 400 },
      n: { "eval:acc": 20, "ops:latency": 20 },
    },
  ],
  unranked: [],
  matched: 2,
  left_out: { no_value: 0, not_finished: 0 },
  filter_error: null,
  unavailable_dataset_count: 0,
  count: 2,
  next: null,
  snapshot: "a".repeat(64),
};

export const detailUrl = endpoints.develop.w5.leaderboard(ID);

export function setViewport(width) {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    return {
      matches: Boolean(max) && width <= Number(max[1]),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    };
  };
}

export function renderBoard(board = baseBoard) {
  http.get.mockImplementation(() =>
    Promise.resolve({ data: { status: true, result: board } }),
  );
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 5000 } },
  });
  const view = render(
    createElement(
      QueryClientProvider,
      { client },
      createElement(LeaderboardBoard, { id: ID }),
    ),
  );
  return { ...view, client };
}
