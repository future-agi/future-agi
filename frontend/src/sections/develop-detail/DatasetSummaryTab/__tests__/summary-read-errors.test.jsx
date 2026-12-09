/* eslint-disable react/prop-types */
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));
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
vi.mock("../DatasetVerdictCard", () => ({ default: () => null }));
vi.mock("../EvalsCard/ExperimentEvalsCard", () => ({
  default: ({ fallback }) => fallback,
}));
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
import PromptCard from "../PromptCard";
import AnnotationCard from "../AnnotationCard";
import EvalsCard from "../EvalsCard/EvalsCard";
import { useAnnotationSummary, useEvalStats } from "../summaryApi";

const emptyAnnotation = {
  header: {},
  labels: [],
  annotators: [],
  judge_agreement: null,
  review: { reviewed_rows: 0, total_rows: 4, annotators: 0, queue: null },
};
const scope = { splitIds: ["split-a"], version: "snapshot-a" };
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
function failure(status = 503) {
  return Object.assign(
    new Error(
      status === 409
        ? "Historical summary evidence is unavailable"
        : "Summary read failed",
    ),
    {
      response: { status, data: { detail: "Summary evidence is unavailable" } },
      statusCode: status,
    },
  );
}
const callsFor = (suffix) =>
  mocks.get.mock.calls.filter(([url]) => url.endsWith(suffix));

beforeEach(() => {
  mocks.get.mockReset();
  mocks.get.mockImplementation(async (url) => {
    if (url.endsWith("/eval-stats/")) return { data: { result: [] } };
    if (url.endsWith("/annotation-summary/"))
      return { data: { result: emptyAnnotation } };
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

describe("dataset summary response validation", () => {
  it.each([
    ["missing evaluation result", useEvalStats, {}],
    ["null evaluation result", useEvalStats, { result: null }],
    ["object evaluation result", useEvalStats, { result: {} }],
    ["missing annotation result", useAnnotationSummary, {}],
    ["null annotation result", useAnnotationSummary, { result: null }],
    ["array annotation result", useAnnotationSummary, { result: [] }],
    ["incomplete annotation result", useAnnotationSummary, { result: {} }],
  ])(
    "rejects a %s rather than returning empty success",
    async (_label, useReader, body) => {
      mocks.get.mockResolvedValue({ data: body });
      const { result } = renderHook(() => useReader("d1", scope), {
        wrapper: wrapperFor(),
      });
      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(result.current.error).toBeInstanceOf(Error);
      expect(result.current.isSuccess).toBe(false);
      expect(result.current.data).toBeUndefined();
    },
  );

  it.each([
    ["evaluations", useEvalStats, []],
    ["annotations", useAnnotationSummary, emptyAnnotation],
  ])(
    "accepts genuine empty %s evidence",
    async (_label, useReader, payload) => {
      mocks.get.mockResolvedValue({ data: { result: payload } });
      const { result } = renderHook(() => useReader("d1", scope), {
        wrapper: wrapperFor(),
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(result.current.data).toEqual(payload);
    },
  );

  it.each([403, 409, 503])(
    "keeps a refused scoped read as an error for HTTP %s",
    async (status) => {
      const error = failure(status);
      mocks.get.mockRejectedValue(error);
      const { result } = renderHook(() => useEvalStats("d1", scope), {
        wrapper: wrapperFor(),
      });
      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(result.current.error).toBe(error);
      expect(result.current.data).toBeUndefined();
      expect(mocks.get).toHaveBeenCalledTimes(1);
      expect(mocks.get).toHaveBeenCalledWith(
        "/model-hub/dataset/d1/eval-stats/",
        {
          params: { split_ids: "split-a", version: "snapshot-a" },
        },
      );
    },
  );
});

describe("dataset summary visible read recovery", () => {
  it.each([
    ["evaluations", EvalsCard, "/eval-stats/", [], "No evaluations added"],
    [
      "prompts",
      PromptCard,
      "/run-prompt-stats/",
      { prompts: [] },
      "No prompts added",
    ],
    [
      "annotations",
      AnnotationCard,
      "/annotation-summary/",
      emptyAnnotation,
      "No annotation labels added",
    ],
  ])(
    "shows a retryable %s failure and only shows empty after recovery",
    async (_label, Card, suffix, payload, emptyText) => {
      mocks.get
        .mockRejectedValueOnce(failure())
        .mockResolvedValue({ data: { result: payload } });
      render(<Card datasetId="d1" splitIds={["split-a"]} />, {
        wrapper: wrapperFor(),
      });
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(
        /unavailable|failed|could not|unable|error/i,
      );
      expect(screen.queryByText(emptyText)).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: /retry|try again/i }));
      await screen.findByText(emptyText);
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(callsFor(suffix)).toHaveLength(2);
      for (const [, config] of callsFor(suffix))
        expect(config.params).toMatchObject({ split_ids: "split-a" });
    },
  );

  it.each([{}, { result: null }, { result: {} }, { result: { prompts: {} } }])(
    "shows malformed prompt evidence as a retryable failure (%j)",
    async (body) => {
      mocks.get.mockResolvedValue({ data: body });
      render(<PromptCard datasetId="d1" />, { wrapper: wrapperFor() });
      await screen.findByRole("alert");
      expect(
        screen.getByRole("button", { name: /retry|try again/i }),
      ).toBeEnabled();
      expect(screen.queryByText("No prompts added")).not.toBeInTheDocument();
    },
  );

  it("does not replace a refused historical scope with current prompt evidence", async () => {
    mocks.get.mockRejectedValue(failure(409));
    render(<PromptCard datasetId="d1" {...scope} />, { wrapper: wrapperFor() });
    await screen.findByRole("alert");
    expect(screen.queryByText("No prompts added")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /retry|try again/i }));
    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(2));
    for (const [, config] of mocks.get.mock.calls) {
      expect(config.params).toMatchObject({
        split_ids: "split-a",
        version: "snapshot-a",
      });
    }
  });

  it("propagates annotation failure through the parent without fabricating reviewed counts", async () => {
    let unavailable = true;
    mocks.get.mockImplementation(async (url) => {
      if (url.endsWith("/annotation-summary/")) {
        if (unavailable) throw failure();
        return {
          data: {
            result: {
              ...emptyAnnotation,
              review: {
                reviewed_rows: 3,
                total_rows: 4,
                annotators: 2,
                queue: null,
              },
            },
          },
        };
      }
      if (url.endsWith("/eval-stats/")) return { data: { result: [] } };
      if (url.endsWith("/splits/"))
        return { data: { result: { splits: knownSplits } } };
      throw new Error(`Unexpected summary read: ${url}`);
    });
    render(<DatasetSummaryTab datasetId="d1" setCurrentTabs={vi.fn()} />, {
      wrapper: wrapperFor("/datasets/d1?stab=human&ssplit=split-a"),
    });
    await screen.findByRole("alert");
    expect(screen.queryByText("0 / 0")).not.toBeInTheDocument();
    expect(
      screen.queryByText("No annotation labels added"),
    ).not.toBeInTheDocument();
    unavailable = false;
    fireEvent.click(screen.getByRole("button", { name: /retry|try again/i }));
    expect(await screen.findByText("3 / 4")).toBeInTheDocument();
    expect(screen.getByText("(75%)")).toBeInTheDocument();
    expect(callsFor("/annotation-summary/")).toHaveLength(2);
    for (const [, config] of callsFor("/annotation-summary/")) {
      expect(config.params).toMatchObject({ split_ids: "split-a" });
    }
  });
});
