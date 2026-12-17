/* eslint-disable react/prop-types */
// The Summary keeps its split and filter selection in the URL. A split id
// that no longer exists must not keep every read failing, and a filter id
// that cannot be resolved yet must survive removing another chip.
import React from "react";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  splitSelect: vi.fn(),
  columns: [],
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
  useGetDatasetDetail: () => ({ data: { column_config: mocks.columns } }),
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
vi.mock("../SplitSelect", () => ({
  default: (props) => {
    mocks.splitSelect(props);
    return <div data-testid="split-value">{props.value.join(",")}</div>;
  },
}));
vi.mock("../FilterSummary", () => ({ default: () => null }));
// The chip's delete icon is the clickable element MUI clones onto.
vi.mock("src/components/iconify", () => ({
  default: ({ onClick, className }) => (
    <span data-testid="icon" className={className} onClick={onClick} />
  ),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));

import DatasetSummaryTab from "../DatasetSummaryTab";

const emptyAnnotation = {
  header: {},
  labels: [],
  annotators: [],
  judge_agreement: null,
  review: { reviewed_rows: 0, total_rows: 4, annotators: 0, queue: null },
};
const clients = [];
function LocationProbe() {
  const location = useLocation();
  return <output data-testid="search">{location.search}</output>;
}
function renderAt(path) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  clients.push(client);
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route
            path="/datasets/:dataset"
            element={
              <>
                <DatasetSummaryTab datasetId="d1" setCurrentTabs={vi.fn()} />
                <LocationProbe />
              </>
            }
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}
const searchParam = (key) =>
  new URLSearchParams(screen.getByTestId("search").textContent).get(key);
const callsFor = (suffix) =>
  mocks.get.mock.calls.filter(([url]) => url.endsWith(suffix));
const scopedCalls = () => [
  ...callsFor("/eval-stats/"),
  ...callsFor("/annotation-summary/"),
  ...callsFor("/run-prompt-stats/"),
];
function deferred() {
  let resolve;
  const promise = new Promise((r) => {
    resolve = r;
  });
  return { promise, resolve };
}
function refused(status) {
  return Object.assign(new Error("Summary read refused"), {
    response: { status, data: { detail: "Summary selection not found." } },
    statusCode: status,
  });
}
let splitsRead;

beforeEach(() => {
  vi.clearAllMocks();
  mocks.columns = [];
  splitsRead = deferred();
  mocks.get.mockImplementation(async (url, config) => {
    if (url.endsWith("/splits/")) return splitsRead.promise;
    const splitIds = (config?.params?.split_ids ?? "").split(",");
    if (splitIds.includes("split-gone")) throw refused(404);
    if (url.endsWith("/eval-stats/")) return { data: { result: [] } };
    if (url.endsWith("/annotation-summary/"))
      return { data: { result: emptyAnnotation } };
    if (url.endsWith("/run-prompt-stats/"))
      return { data: { result: { prompts: [] } } };
    throw new Error(`Unexpected summary read: ${url}`);
  });
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
});

const listSplits = async (splits) => {
  await act(async () => {
    splitsRead.resolve({ data: { result: { splits } } });
    await splitsRead.promise;
  });
};

describe("summary split selection against the dataset's splits", () => {
  it("keeps the URL split selection and its scope while the split list loads", async () => {
    renderAt("/datasets/d1?ssplit=split-gone");
    await waitFor(() =>
      expect(callsFor("/eval-stats/").length).toBeGreaterThan(0),
    );
    expect(searchParam("ssplit")).toBe("split-gone");
    expect(screen.getByTestId("split-value")).toHaveTextContent("split-gone");
    for (const [, config] of scopedCalls())
      expect(config.params).toMatchObject({ split_ids: "split-gone" });
  });

  it("drops a split that is not in the loaded list and stops sending it", async () => {
    renderAt("/datasets/d1?ssplit=split-gone");
    await waitFor(() =>
      expect(callsFor("/eval-stats/").length).toBeGreaterThan(0),
    );
    const before = mocks.get.mock.calls.length;
    await listSplits([{ id: "split-a", name: "smoke", row_count: 2 }]);
    await waitFor(() => expect(searchParam("ssplit")).toBeNull());
    expect(screen.getByTestId("split-value")).toHaveTextContent("");
    await screen.findByText("No evaluations added");
    const after = mocks.get.mock.calls
      .slice(before)
      .filter(([url]) => !url.endsWith("/splits/"));
    expect(after.length).toBeGreaterThan(0);
    for (const [, config] of after)
      expect(config.params.split_ids).toBeUndefined();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("drops an unknown split when the loaded list is empty", async () => {
    renderAt("/datasets/d1?ssplit=split-gone&stab=human");
    await listSplits([]);
    await waitFor(() => expect(searchParam("ssplit")).toBeNull());
    expect(searchParam("stab")).toBe("human");
    await waitFor(() =>
      expect(
        callsFor("/annotation-summary/").some(
          ([, config]) => config.params.split_ids === undefined,
        ),
      ).toBe(true),
    );
  });

  it("keeps the known splits exact when only some are unknown", async () => {
    renderAt("/datasets/d1?ssplit=split-a,split-gone,split-b&version=v2");
    await waitFor(() =>
      expect(callsFor("/eval-stats/").length).toBeGreaterThan(0),
    );
    const before = mocks.get.mock.calls.length;
    await listSplits([
      { id: "split-a", name: "smoke", row_count: 2 },
      { id: "split-b", name: "hard", row_count: 3 },
    ]);
    await waitFor(() => expect(searchParam("ssplit")).toBe("split-a,split-b"));
    expect(searchParam("version")).toBe("v2");
    await screen.findByText("No evaluations added");
    const after = mocks.get.mock.calls
      .slice(before)
      .filter(([url]) => !url.endsWith("/splits/"));
    expect(after.length).toBeGreaterThan(0);
    for (const [, config] of after)
      expect(config.params).toMatchObject({
        split_ids: "split-a,split-b",
        version: "v2",
      });
  });

  it("leaves a fully known split selection untouched", async () => {
    renderAt("/datasets/d1?ssplit=split-a");
    await listSplits([{ id: "split-a", name: "smoke", row_count: 2 }]);
    await screen.findByText("No evaluations added");
    expect(searchParam("ssplit")).toBe("split-a");
    for (const [, config] of scopedCalls())
      expect(config.params).toMatchObject({ split_ids: "split-a" });
  });
});

describe("summary filter chips with unresolved eval ids", () => {
  it.each([
    ["refused", () => Promise.reject(refused(409))],
    ["still loading", () => new Promise(() => {})],
  ])(
    "keeps eval ids in the URL when another chip is removed while the eval read is %s",
    async (_label, evalRead) => {
      mocks.columns = [
        { id: "col-q", name: "question", origin_type: "others" },
      ];
      const base = mocks.get.getMockImplementation();
      mocks.get.mockImplementation((url, config) =>
        url.endsWith("/eval-stats/") && !config?.params?.column_ids
          ? evalRead()
          : base(url, config),
      );
      renderAt("/datasets/d1?version=v2&sfilter=eval-a,col-q,eval-b");
      await listSplits([]);
      const chip = await screen.findByRole("button", { name: /question/ });
      fireEvent.click(chip.querySelector('[data-testid="icon"]'));
      await waitFor(() => expect(searchParam("sfilter")).toBe("eval-a,eval-b"));
      expect(screen.queryByText("question")).not.toBeInTheDocument();
    },
  );

  it("removes only the clicked eval chip once evals resolve", async () => {
    const stats = [
      {
        id: "template-a",
        name: "Correctness",
        output_type: "Pass/Fail",
        result: [
          { id: "eval-a", name: "Answer correctness" },
          { id: "eval-b", name: "Tone" },
        ],
      },
    ];
    const base = mocks.get.getMockImplementation();
    mocks.get.mockImplementation((url, config) =>
      url.endsWith("/eval-stats/")
        ? Promise.resolve({ data: { result: stats } })
        : base(url, config),
    );
    renderAt("/datasets/d1?sfilter=template-a,eval-missing");
    await listSplits([]);
    const chip = await screen.findByRole("button", { name: /Correctness/ });
    fireEvent.click(chip.querySelector('[data-testid="icon"]'));
    await waitFor(() => expect(searchParam("sfilter")).toBe("eval-missing"));
  });
});
