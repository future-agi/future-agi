import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    sharedLinks: { resolve: (token) => `/tracer/shared/${token}/` },
  },
}));
const { default: SharedDatasetView } = await import("../SharedDatasetView");

afterEach(cleanup);

it("renders populated metrics, evaluations and separate trial answers", () => {
  const data = {
    name: "Shared examples",
    version: { number: 1, tags: [] },
    columns: [{ id: "question", name: "question", data_type: "text" }],
    rows: {
      page: 1,
      page_size: 50,
      total: 1,
      items: [{ row_id: "example", n: 1, values: { question: "Example" } }],
    },
    experiments: {
      runs: [1, 2]
        .map((trial) => ({
          run_id: `run:trial:${trial}`,
          label: `Run ${trial} · Trial ${trial}`,
          name: "Run",
          scored: 1,
          total: 1,
          metrics: [
            { key: "correct", name: "Correctness", pass_rate: 2 - trial },
          ],
        }))
        .concat([
          {
            run_id: "legacy:variant:output",
            label: "Run 3",
            name: "Legacy experiment · Variant",
            scored: 1,
            total: 1,
            metrics: [
              { key: "quality", name: "Quality", avg: 0.75, pass_rate: null },
            ],
          },
          {
            run_id: "legacy:unmapped:output",
            label: "Run 4",
            name: "Older snapshot",
            scored: 0,
            total: 1,
            metrics: [],
            availability:
              "Legacy snapshot has no recorded source-row identities.",
          },
        ]),
      results: {
        example: [
          {
            run_id: "run:trial:1",
            output: "Original output",
            evals: [{ name: "Correctness", display: "Pass" }],
          },
          {
            run_id: "run:trial:2",
            output: "Second output",
            evals: [{ name: "Correctness", display: "Fail" }],
          },
          {
            run_id: "legacy:variant:output",
            output: "Legacy answer",
            evals: [{ name: "Quality", display: "0.75" }],
          },
        ],
      },
    },
  };
  render(
    <HelmetProvider>
      <QueryClientProvider client={new QueryClient()}>
        <SharedDatasetView token="public-example" shared={{ data }} />
      </QueryClientProvider>
    </HelmetProvider>,
  );
  fireEvent.click(screen.getByRole("tab", { name: "Experiments" }));
  for (const text of [
    "Correctness 100%",
    "Correctness 0%",
    "Correctness Pass",
    "Correctness Fail",
    "Original output",
    "Second output",
    "Legacy answer",
  ]) {
    expect(screen.getByText(text)).toBeTruthy();
  }
  expect(screen.getAllByText("Quality 0.75")).toHaveLength(2);
  expect(screen.getAllByTestId("shared-run")).toHaveLength(4);
  expect(
    screen.getByText("Legacy snapshot has no recorded source-row identities."),
  ).toBeTruthy();
  expect(screen.getAllByText("1 of 1 scored")).toHaveLength(3);
  expect(screen.getAllByText("Run 1 · Trial 1")).toHaveLength(2);
  expect(screen.getAllByText("Run 2 · Trial 2")).toHaveLength(2);
});
