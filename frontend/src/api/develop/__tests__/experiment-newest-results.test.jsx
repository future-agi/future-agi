/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  isEmptyInlineRunCatalog,
  shouldUseClassicSummaryFallback,
  useExperimentDetail,
} from "../runs";
import ExperimentMatrix from "src/pages/dashboard/Develop/ExperimentMatrix";

const http = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: http,
  endpoints: {
    develop: {
      experiment: {
        getExperimentDetails: (id) => `/model-hub/experiments/v2/${id}/`,
      },
    },
  },
}));
vi.mock("src/sections/experiment-detail/matrix/MatrixView", () => ({
  default: ({ runIds }) => <div data-testid="matrix">{runIds.join(",")}</div>,
}));

const ID = "11111111-1111-4111-8111-111111111111";
const run = (n) => ({
  run_id: `00000000-0000-4000-8000-00000000000${n}`,
  label: `#${n}`,
  status: "completed",
  dataset_version: { id: "v", number: 1, content_hash: "h" },
  trials: 1,
  eval_versions: [],
});

// GET experiments/v2/{id}/ as the server answers it (the read's fields only).
const detail = (over) => ({
  id: ID,
  dataset_id: "22222222-2222-4222-8222-222222222222",
  snapshot_dataset_id: "33333333-3333-4333-8333-333333333333",
  status: "Completed",
  runs: [run(2), run(1)],
  runs_total: 2,
  runs_has_more: false,
  runs_next: null,
  runs_availability: { available: true, status: 200, reason: null },
  opens_in_full_results: true,
  ...over,
});

function Reader({ name }) {
  const { data } = useExperimentDetail(ID);
  if (!data) return null;
  return (
    <output data-testid={name}>
      {JSON.stringify({
        runs: data.runs.length,
        partial: data.partial_runs_total ?? 0,
        emptyCatalog: isEmptyInlineRunCatalog(data),
        classicSummary: shouldUseClassicSummaryFallback(data),
      })}
    </output>
  );
}

const clients = [];
function mount() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  clients.push(client);
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[`/experiment/${ID}/matrix`]}>
          <Routes>
            <Route
              path="/experiment/:experimentId/matrix"
              element={
                <>
                  <Reader name="header" />
                  <Reader name="data" />
                  <ExperimentMatrix />
                </>
              }
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}
const read = (name) => JSON.parse(screen.getByTestId(name).textContent);

beforeEach(() => http.get.mockReset());
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
});

describe("which view holds an experiment's newest results", () => {
  it("leaves the partial runs out of every screen when the server says so", async () => {
    http.get.mockResolvedValue({
      data: { status: true, result: detail({ opens_in_full_results: false }) },
    });
    mount();

    await waitFor(() => expect(screen.getByTestId("header")).toBeVisible());
    const original = {
      runs: 0,
      partial: 2,
      emptyCatalog: true,
      classicSummary: true,
    };
    expect(read("header")).toEqual(original);
    expect(read("data")).toEqual(original);
    expect(screen.getByTestId("matrix")).toHaveTextContent(/^$/);
    // One read serves them all.
    expect(http.get).toHaveBeenCalledTimes(1);
  });

  it.each([true, null, undefined])(
    "keeps the recorded runs when the server does not (%s)",
    async (answer) => {
      http.get.mockResolvedValue({
        data: {
          status: true,
          result: detail({ opens_in_full_results: answer }),
        },
      });
      mount();

      await waitFor(() => expect(screen.getByTestId("data")).toBeVisible());
      expect(read("data")).toEqual({
        runs: 2,
        partial: 0,
        emptyCatalog: false,
        classicSummary: false,
      });
      expect(screen.getByTestId("matrix")).toHaveTextContent(run(1).run_id);
    },
  );

  it("keeps the runs of an experiment that has no original view", async () => {
    http.get.mockResolvedValue({
      data: {
        status: true,
        result: detail({
          opens_in_full_results: false,
          snapshot_dataset_id: null,
        }),
      },
    });
    mount();

    await waitFor(() => expect(screen.getByTestId("data")).toBeVisible());
    expect(read("data").runs).toBe(2);
  });
});
