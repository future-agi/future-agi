import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";

const getMock = vi.fn();
const postMock = vi.fn();

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => getMock(...args),
      post: (...args) => postMock(...args),
    },
  };
});

vi.mock("../ChartsContainer/ColumnBarChart", () => ({
  default: () => <div data-testid="column-bar-chart" />,
}));
vi.mock("../CompareDatasetSummaryIcon", () => ({
  default: () => <span data-testid="compare-icon" />,
}));

import PromptCard from "../PromptCard";
import DatasetComparePromptSummary from "../DatasetComparePromptSummary";

describe("Prompt summary null avgTime handling", () => {
  beforeEach(() => {
    getMock.mockReset();
    postMock.mockReset();
  });

  it("renders 'unknown' instead of bare 'ms' when PromptCard avgTime is null", async () => {
    getMock.mockResolvedValue({
      data: {
        result: {
          avgTokens: 42,
          avgCost: 0.0012,
          avgTime: null,
          prompts: [{ name: "P1", inputToken: 10, outputToken: 32, totalToken: 42 }],
        },
      },
    });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    render(
      <QueryClientProvider client={qc}>
        <PromptCard datasetId="ds-1" />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("unknown")).toBeInTheDocument();
    expect(screen.queryByText(/^ms$/)).not.toBeInTheDocument();
    expect(screen.getByText("42")).toBeInTheDocument();
  });

  it("renders '<value>ms' when PromptCard avgTime is finite", async () => {
    getMock.mockResolvedValue({
      data: {
        result: {
          avgTokens: 42,
          avgCost: 0.0012,
          avgTime: 185,
          prompts: [{ name: "P1", inputToken: 10, outputToken: 32, totalToken: 42 }],
        },
      },
    });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    render(
      <QueryClientProvider client={qc}>
        <PromptCard datasetId="ds-1" />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("185ms")).toBeInTheDocument();
    expect(screen.queryByText("unknown")).not.toBeInTheDocument();
  });

  it("renders 'unknown' instead of bare 'ms' in DatasetComparePromptSummary when avgTime is null", async () => {
    postMock.mockResolvedValue({
      data: {
        result: {
          "ds-1": {
            // functions.py get_prompt_stats, through compare-stats.
            avg_tokens: 10,
            avg_cost: 0.001,
            avg_time: null,
            prompts: [
              {
                id: "rp-1",
                name: "P1",
                input_token: 4,
                output_token: 6,
                total_token: 10,
              },
            ],
          },
        },
      },
    });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    render(
      <QueryClientProvider client={qc}>
        <DatasetComparePromptSummary
          isCompare={false}
          currentDataset="ds-1"
          selectedDatasets={["ds-1"]}
          selectedIndex={0}
          commonColumn={[]}
          baseColumn="input"
          selectedDatasetData={["Dataset A"]}
        />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("unknown")).toBeInTheDocument();
    expect(screen.queryByText(/^ms$/)).not.toBeInTheDocument();
  });
});
