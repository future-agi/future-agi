/* eslint-disable react/prop-types */
import React from "react";
import {
  cleanup,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  verdict: vi.fn(),
  borrowed: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: {
    dataset: {
      evalsSummary: (id) => `/model-hub/dataset/${id}/eval-stats/`,
      annotationSummary: (id) => `/model-hub/dataset/${id}/annotation-summary/`,
      promptSummary: (id) => `/model-hub/dataset/${id}/run-prompt-stats/`,
    },
    develop: { splits: { list: (id) => `/model-hub/datasets/${id}/splits/` } },
  },
}));
vi.mock("src/launch/launchSwitch", () => ({ isSurfaceShown: () => true }));
vi.mock("../ClassicDatasetSummary", () => ({ default: () => null }));
vi.mock("src/api/develop/develop-detail", () => ({
  useGetDatasetDetail: () => ({ data: { column_config: [] } }),
}));
vi.mock("../../states", () => ({
  useRunPromptStoreShallow: (select) => select({ setOpenRunPrompt: vi.fn() }),
  useRunEvaluationStoreShallow: (select) =>
    select({ setOpenRunEvaluation: vi.fn() }),
  useRunAnnotationsStore: () => ({ setOpenRunAnnotations: vi.fn() }),
}));
vi.mock("../DatasetVerdictCard", () => ({
  default: (props) => {
    mocks.verdict(props);
    return null;
  },
}));
vi.mock("../EvalsCard/ExperimentEvalsCard", () => ({
  default: (props) => {
    mocks.borrowed(props);
    return props.fallback;
  },
}));
// Keep the real cards/readers; only replace rendering and unrelated action leaves.
vi.mock("../EvalsCard/EvalsCardGraphs", () => ({
  default: ({ data, isPending, isLoading, emptyComponent }) =>
    isPending || isLoading ? null : data?.length ? (
      <div>Evaluation rows</div>
    ) : (
      emptyComponent
    ),
}));
vi.mock("../EmptyCard", () => ({ default: ({ title }) => <div>{title}</div> }));
vi.mock("../ChartsContainer/ColumnBarChart", () => ({ default: () => null }));
vi.mock("../AnnotationsChartsRenderer", () => ({ default: () => null }));
vi.mock("../AnnotatorPerformace", () => ({ default: () => null }));
vi.mock("../JudgeHumanMatrix", () => ({ default: () => null }));
vi.mock("../SplitSelect", () => ({ default: () => null }));
vi.mock("../FilterSummary", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));

import DatasetSummaryTab from "../DatasetSummaryTab";
import AnnotationCard from "../AnnotationCard";
import PromptCard from "../PromptCard";
import {
  flattenEvalStats,
  useAnnotationSummary,
  useEvalStats,
} from "../summaryApi";

const annotation = {
  header: { dataset_coverage: 25, overall_agreement: null },
  labels: [],
  annotators: [],
  review: { reviewed_rows: 3, total_rows: 4, annotators: 2, queue: null },
  judge_agreement: null,
};
const legacyStats = [
  {
    id: "template-a",
    name: "Correctness",
    output_type: "Pass/Fail",
    result: [
      {
        id: "eval-a",
        name: "Answer correctness",
        total_cells: 4,
        output: { pass: 75, fail: 25, pass_count: 3, fail_count: 1 },
      },
    ],
  },
];
// The splits the URL scopes in these tests name; the Summary drops a URL
// split id the dataset's split list does not contain.
const knownSplits = [
  { id: "split-a", name: "smoke", row_count: 2 },
  { id: "split-b", name: "hard", row_count: 2 },
];
const clients = [];
function wrapperFor(path = "/datasets/d1") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  clients.push(client);
  return function Wrapper({ children }) {
    return (
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/datasets/:dataset" element={children} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );
  };
}
const callsFor = (suffix) =>
  mocks.get.mock.calls.filter(([url]) => url.endsWith(suffix));

beforeEach(() => {
  vi.clearAllMocks();
  mocks.get.mockImplementation(async (url) => {
    if (url.endsWith("/eval-stats/")) return { data: { result: [] } };
    if (url.endsWith("/annotation-summary/"))
      return { data: { result: annotation } };
    if (url.endsWith("/run-prompt-stats/"))
      return { data: { result: { prompts: [] } } };
    if (url.endsWith("/splits/"))
      return { data: { result: { splits: knownSplits } } };
    throw new Error(`Unexpected summary read: ${url}`);
  });
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
});

describe("dataset summary stored evidence adapter", () => {
  it("converts the legacy percentage to a fraction and retains exact scored and failing counts", () => {
    expect(flattenEvalStats(legacyStats)).toEqual([
      expect.objectContaining({
        id: "eval-a",
        passRate: 0.75,
        scored: 4,
        failing: 1,
        errors: null,
      }),
    ]);
  });

  it("retains measured zero without inventing missing measurements", () => {
    const [row] = flattenEvalStats([
      {
        ...legacyStats[0],
        result: [
          {
            id: "eval-zero",
            total_cells: 4,
            output: { pass: 0, fail: 100, pass_count: 0, fail_count: 4 },
          },
        ],
      },
    ]);
    expect(row).toMatchObject({
      passRate: 0,
      scored: 4,
      failing: 4,
      errors: null,
    });
    const [missing] = flattenEvalStats([
      { ...legacyStats[0], result: [{ id: "eval-new" }] },
    ]);
    expect(missing).toMatchObject({
      passRate: null,
      scored: null,
      errors: null,
      failing: null,
    });
  });

  it("keeps enriched fractional values and explicit error measurements", () => {
    const [row] = flattenEvalStats([
      {
        ...legacyStats[0],
        result: [
          {
            ...legacyStats[0].result[0],
            pass_rate: 0.5,
            scored: 2,
            errors: 0,
            below_threshold: 1,
          },
        ],
      },
    ]);
    expect(row).toMatchObject({
      passRate: 0.5,
      scored: 2,
      errors: 0,
      failing: 1,
    });
  });
});

describe("dataset summary scope wiring", () => {
  it.each([
    ["evaluations", useEvalStats, "/eval-stats/"],
    ["human review", useAnnotationSummary, "/annotation-summary/"],
  ])(
    "isolates %s reads when split and version change",
    async (_label, useReader, suffix) => {
      const { result, rerender } = renderHook(
        ({ scope }) => useReader("d1", scope),
        {
          wrapper: wrapperFor(),
          initialProps: {
            scope: { splitIds: ["split-a"], version: "snapshot-a" },
          },
        },
      );
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      rerender({ scope: { splitIds: ["split-b"], version: "snapshot-b" } });
      await waitFor(() => expect(callsFor(suffix)).toHaveLength(2));
      expect(callsFor(suffix).map(([, config]) => config.params)).toEqual([
        { split_ids: "split-a", version: "snapshot-a" },
        { split_ids: "split-b", version: "snapshot-b" },
      ]);
    },
  );

  it.each(["evals", "prompt", "human"])(
    "propagates URL scope through the parent and the %s card",
    async (tab) => {
      render(<DatasetSummaryTab datasetId="d1" setCurrentTabs={vi.fn()} />, {
        wrapper: wrapperFor(
          `/datasets/d1?stab=${tab}&ssplit=split-a,split-b&version=snapshot-a`,
        ),
      });
      const childSuffix =
        tab === "prompt" ? "/run-prompt-stats/" : "/annotation-summary/";
      await waitFor(() =>
        expect(callsFor(childSuffix).length).toBeGreaterThan(0),
      );
      await waitFor(() =>
        expect(callsFor("/eval-stats/").length).toBeGreaterThan(0),
      );
      if (tab === "human") await screen.findByText("3 / 4");
      for (const suffix of [
        "/eval-stats/",
        "/annotation-summary/",
        ...(tab === "prompt" ? [childSuffix] : []),
      ]) {
        for (const [, config] of callsFor(suffix)) {
          expect(config?.params).toMatchObject({
            split_ids: "split-a,split-b",
            version: "snapshot-a",
          });
        }
      }
    },
  );

  it("combines prompt selection with split and version on a standalone card", async () => {
    render(
      <PromptCard
        datasetId="d1"
        selectedColumns={["prompt-a", "prompt-b"]}
        splitIds={["split-a"]}
        version="snapshot-a"
      />,
      { wrapper: wrapperFor() },
    );
    await screen.findByText("No prompts added");
    expect(callsFor("/run-prompt-stats/")).toHaveLength(1);
    expect(callsFor("/run-prompt-stats/")[0][1].params).toEqual({
      prompt_ids: "prompt-a,prompt-b",
      split_ids: "split-a",
      version: "snapshot-a",
    });
  });

  it("scopes standalone annotation reads", async () => {
    render(
      <AnnotationCard
        datasetId="d1"
        splitIds={["split-a"]}
        version="snapshot-a"
      />,
      {
        wrapper: wrapperFor(),
      },
    );
    await waitFor(() =>
      expect(callsFor("/annotation-summary/")).toHaveLength(1),
    );
    expect(callsFor("/annotation-summary/")[0][1].params).toEqual({
      split_ids: "split-a",
      version: "snapshot-a",
    });
  });

  it("uses supplied annotation evidence without a fallback network read", async () => {
    render(
      <AnnotationCard
        datasetId="d1"
        summary={annotation}
        splitIds={["split-a"]}
        version="snapshot-a"
      />,
      {
        wrapper: wrapperFor(),
      },
    );
    await screen.findByText("Dataset coverage");
    expect(callsFor("/annotation-summary/")).toEqual([]);
  });

  it("shows persisted review counts rather than deriving them from label coverage", async () => {
    render(<DatasetSummaryTab datasetId="d1" setCurrentTabs={vi.fn()} />, {
      wrapper: wrapperFor("/datasets/d1?stab=human&ssplit=split-a"),
    });
    expect(await screen.findByText("3 / 4")).toBeInTheDocument();
    expect(screen.getByText("(75%)")).toBeInTheDocument();
    expect(screen.getByText("Reviewers").parentElement).toHaveTextContent("2");
  });

  it.each(["ssplit=split-a", "version=snapshot-a"])(
    "does not mount unscoped verdict or borrowed evidence under %s",
    async (scope) => {
      render(<DatasetSummaryTab datasetId="d1" setCurrentTabs={vi.fn()} />, {
        wrapper: wrapperFor(`/datasets/d1?${scope}`),
      });
      await screen.findByText("No evaluations added");
      expect(mocks.verdict).not.toHaveBeenCalled();
      expect(mocks.borrowed).not.toHaveBeenCalled();
    },
  );

  it("retains verdict and borrowed evidence for an unfiltered live dataset", async () => {
    render(<DatasetSummaryTab datasetId="d1" setCurrentTabs={vi.fn()} />, {
      wrapper: wrapperFor(),
    });
    await screen.findByText("No evaluations added");
    expect(mocks.verdict).toHaveBeenCalled();
    expect(mocks.borrowed).toHaveBeenCalled();
  });
});
