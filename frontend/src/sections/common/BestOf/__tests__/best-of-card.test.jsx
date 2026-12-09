import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  cleanup,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import BestOfCard from "../BestOfCard";

const h = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: h.get },
  };
});
vi.mock("src/sections/common/Collab/routeOffer", () => ({
  analysisRouteOffered: () => true,
}));

const runs = [
  { run_id: "r1", label: "First" },
  { run_id: "r2", label: "Second" },
];
const path = "/model-hub/datasets/dataset/best-of/";
const snapshot = (id, extra = {}) => ({
  id,
  status: "completed",
  run_ids: ["r1", "r2"],
  row_ids: null,
  mode: "max_score",
  eval_name: "Quality",
  output_type: "score",
  rows: [
    {
      example_id: "example",
      winner: "r1",
      scores: { r1: 0.9, r2: 0.1 },
      tied: [],
      skipped: false,
    },
  ],
  ...extra,
});
let client;
beforeEach(() => {
  h.get.mockReset();
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  window.history.pushState({}, "", "/");
});

function open(pinned = null) {
  return renderWithRouter(
    <QueryClientProvider client={client}>
      <BestOfCard datasetId="dataset" exampleId="example" runs={runs} />
    </QueryClientProvider>,
    { route: `/drawer${pinned ? `?bestof=${pinned}` : ""}` },
  );
}

it.each([null, undefined, ["example"]])(
  "does not let an empty selection shadow an older covering snapshot %j",
  async (rowIds) => {
    const older = snapshot("older", { row_ids: rowIds });
    const empty = snapshot("empty", { row_ids: [], rows: [] });
    h.get.mockImplementation(async (_path, { params }) => ({
      data: {
        result: params.id
          ? { older, empty }[params.id]
          : { history: [empty, older] },
      },
    }));
    open();
    expect(await screen.findByTestId("best-of-card")).toHaveAttribute(
      "data-id",
      "older",
    );
    expect(h.get).toHaveBeenCalledWith(path, { params: { id: "older" } });
    expect(h.get).not.toHaveBeenCalledWith(path, { params: { id: "empty" } });
  },
);

it("reads a pinned snapshot directly beyond the history window", async () => {
  const older = snapshot("older");
  const newer = Array.from({ length: 55 }, (_, i) => snapshot(`newer-${i}`));
  h.get.mockImplementation(async (_path, { params }) => ({
    data: {
      result: params.id === "older" ? older : { history: newer.slice(0, 50) },
    },
  }));
  open("older");
  expect(await screen.findByTestId("best-of-card")).toHaveAttribute(
    "data-id",
    "older",
  );
  expect(h.get.mock.calls).toEqual([[path, { params: { id: "older" } }]]);
});

it("requests history filtered before the newest snapshot limit", async () => {
  const older = snapshot("older");
  const newer = Array.from({ length: 55 }, (_, i) =>
    snapshot(`newer-${i}`, { row_ids: ["another"], rows: [] }),
  );
  h.get.mockImplementation(async (_path, { params }) => ({
    data: {
      result: params.id
        ? older
        : {
            history: [...newer, older]
              .filter((rec) =>
                params.example_id
                  ? rec.row_ids == null ||
                    rec.row_ids.includes(params.example_id)
                  : true,
              )
              .slice(0, 50),
          },
    },
  }));
  open();
  expect(await screen.findByTestId("best-of-card")).toHaveAttribute(
    "data-id",
    "older",
  );
  expect(h.get).toHaveBeenCalledWith(path, {
    params: { runs: "r1,r2", example_id: "example" },
  });
});

it.each([
  { row_ids: [] },
  { row_ids: ["another"] },
  { run_ids: ["r1", "outside"] },
  { status: "pending" },
  { rows: [] },
])(
  "does not substitute history for a pinned result outside coverage %j",
  async (extra) => {
    const pinned = snapshot("pinned", extra);
    h.get.mockResolvedValue({ data: { result: pinned } });
    open("pinned");
    await waitFor(() =>
      expect(
        client.getQueryState(["w5-best-of", "dataset", "pinned"])?.status,
      ).toBe("success"),
    );
    expect(screen.queryByTestId("best-of-card")).toBeNull();
    expect(h.get.mock.calls).toEqual([[path, { params: { id: "pinned" } }]]);
  },
);
