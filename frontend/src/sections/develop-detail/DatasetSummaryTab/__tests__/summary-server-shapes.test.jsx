/* eslint-disable react/prop-types */
// The dataset Summary on the shapes the server answers. Sources:
//   run-prompt-stats, eval-stats, compare-stats: futureagi/tfc/utils/functions.py
//     get_prompt_stats and get_eval_stats (pinned by
//     test_dataset_stats_and_delete_column.py and test_dataset_compare_api.py).
//   annotation-summary: AnnotationSummaryResultSerializer holds labels,
//     annotators and header (pinned by test_annotation_summary_scope.py).
import React from "react";
import { cleanup, render, screen, within } from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { palette } from "src/theme/palette";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  answers: {},
  radar: null,
  donut: null,
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: mocks.get, post: mocks.post },
  };
});
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: () => true,
}));
vi.mock("src/sections/develop-detail/DataTab/dataAccessGate", () => ({
  isDevelopEndpointOffered: () => true,
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useGetDatasetDetail: () => ({ data: { column_config: [] } }),
}));
vi.mock("react-apexcharts", () => ({
  default: ({ type, series }) => {
    if (type === "donut") mocks.donut = series;
    return null;
  },
}));
vi.mock("../ChartsContainer/RedarChart", () => ({
  default: ({ data }) => {
    mocks.radar = data;
    return null;
  },
}));
vi.mock("../ChartsContainer/ColumnBarChart", () => ({ default: () => null }));
vi.mock("../AnnotationsChartsRenderer", () => ({
  default: ({ labels }) => <div>{labels.map((l) => l.labelName)}</div>,
}));
vi.mock("../DatasetVerdictCard", () => ({ default: () => null }));
vi.mock("../SummaryClassificationCard", () => ({ default: () => null }));
vi.mock("../SplitSelect", () => ({ default: () => null }));
vi.mock("../FilterSummary", () => ({ default: () => null }));
vi.mock("../EvalsCard/EvalsCard", () => ({ default: () => null }));

import DatasetSummaryTab from "../DatasetSummaryTab";
import DatasetCompareEvalSummary from "../DatasetCompareEvalSummary";
import DatasetComparePromptSummary from "../DatasetComparePromptSummary";
import PromptCard from "../PromptCard";

const promptStats = (avg_time, extra = {}) => ({
  avg_tokens: 120.5,
  avg_cost: 0.0012,
  avg_time,
  prompts: [
    {
      id: "rp-1",
      name: "Answer",
      input_token: 100.5,
      output_token: 20,
      total_token: 120.5,
    },
  ],
  ...extra,
});
const passFail = (rate, passCount, failCount) => ({
  name: "correctness",
  total_pass_rate: rate,
  total_fail_rate: rate == null ? null : 100 - rate,
  total_error_rate: 0,
  total_unknown_rate: 0,
  total_error_count: 0,
  total_unknown_count: 0,
  status: rate == null ? "unknown" : "ok",
  result:
    rate == null
      ? []
      : [
          {
            name: "Correct",
            id: "metric-pf",
            total_cells: passCount + failCount,
            output: {
              pass: rate,
              fail: 100 - rate,
              error: 0,
              unknown: 0,
              pass_count: passCount,
              fail_count: failCount,
              error_count: 0,
              unknown_count: 0,
              status: "ok",
            },
          },
        ],
  output_type: "Pass/Fail",
  id: "template-pf",
});
const score = (avg) => ({
  name: "groundedness",
  total_avg: avg,
  result: [
    {
      name: "Grounded",
      id: "metric-score",
      total_cells: 4,
      output: { p5: 0.1, p50: 0.7, p100: 0.9 },
    },
  ],
  output_type: "score",
  id: "template-score",
});
// Numeric choices: the average is in the choices' own range, which is not a
// percentage.
const rating = (avg) => ({
  name: "rating",
  total_avg: avg,
  result: [
    {
      name: "Rating",
      id: "metric-rating",
      total_cells: 4,
      output: { 1: 25, 5: 75 },
    },
  ],
  output_type: "score",
  id: "template-rating",
  is_numeric_eval: true,
  is_numeric_eval_percentage: false,
});
const annotationSummary = {
  labels: [
    {
      label_id: "label-1",
      label_name: "Helpfulness",
      type: "numeric",
      count_records: 6,
      sum_value: 30,
      avg_value: 5,
      avg_time_taken: null,
      mode_value: 2,
      stddev_value: 3.29,
      label_coverage: 100,
      cat_label_counts: "{}",
      correlation: null,
      range: "0-10",
      graph_data: { "0-2": 3, "8-10": 3 },
      heatmap_data: { "user-1": { "0-2": 3, "8-10": 3 } },
    },
  ],
  annotators: [
    { user_id: "user-1", name: "Ada Lee", avg_time: null, annotations: 6 },
  ],
  header: {
    dataset_coverage: 66.67,
    completion_eta: null,
    overall_agreement: null,
  },
};
const noAnnotations = {
  labels: [],
  annotators: [],
  header: {
    dataset_coverage: 0,
    completion_eta: null,
    overall_agreement: null,
  },
};

const clients = [];
function mount(ui, path = "/datasets/d1") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  clients.push(client);
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/datasets/:dataset" element={ui} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mocks.radar = null;
  mocks.donut = null;
  mocks.answers = {
    "/run-prompt-stats/": promptStats(2000),
    "/eval-stats/": [passFail(66.67, 2, 1)],
    "/annotation-summary/": annotationSummary,
    "/splits/": { splits: [] },
  };
  mocks.get.mockImplementation(async (url) => {
    const key = Object.keys(mocks.answers).find((k) => url.endsWith(k));
    if (!key) throw new Error(`Unexpected summary read: ${url}`);
    return { data: { status: true, result: mocks.answers[key] } };
  });
  mocks.post.mockReset();
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
});

describe("prompt card", () => {
  it("shows the average response time in milliseconds", async () => {
    mount(<PromptCard datasetId="d1" />);
    expect(await screen.findByText("2000ms")).toBeInTheDocument();
    expect(screen.queryByText("2000s")).not.toBeInTheDocument();
    expect(screen.getByText("$0.0012")).toBeInTheDocument();
  });

  it("says unknown when no cell has a latency", async () => {
    mocks.answers["/run-prompt-stats/"] = promptStats(null);
    mount(<PromptCard datasetId="d1" />);
    expect(await screen.findByText("unknown")).toBeInTheDocument();
  });
});

describe("human review tab", () => {
  it("stays after the summary loaded and shows what the server sends", async () => {
    mount(
      <DatasetSummaryTab setCurrentTabs={() => {}} />,
      "/datasets/d1?stab=evals",
    );
    await vi.waitFor(() =>
      expect(
        mocks.get.mock.calls.some(([u]) => u.endsWith("/annotation-summary/")),
      ).toBe(true),
    );
    await new Promise((r) => {
      setTimeout(r, 50);
    });
    expect(
      screen.getByRole("tab", { name: "Human review" }),
    ).toBeInTheDocument();
  });

  it("shows no reviewed rows, queue or judge agreement the server left out", async () => {
    mount(
      <DatasetSummaryTab setCurrentTabs={() => {}} />,
      "/datasets/d1?stab=human",
    );
    expect(await screen.findByText("Helpfulness")).toBeInTheDocument();
    expect(screen.getByText("Ada Lee")).toBeInTheDocument();
    // The label card below keeps its own header, hidden.
    const stat = (label) => screen.getAllByText(label)[0].parentElement;
    expect(within(stat("Reviewers")).getByText("1")).toBeInTheDocument();
    expect(
      within(stat("Dataset coverage")).getByText("66.7%"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Reviewed rows")).not.toBeInTheDocument();
    expect(screen.queryByText("Queue")).not.toBeInTheDocument();
    expect(screen.queryByText(/unavailable/)).not.toBeInTheDocument();
  });

  it("is not offered when nobody annotated the dataset", async () => {
    mocks.answers["/annotation-summary/"] = noAnnotations;
    mount(
      <DatasetSummaryTab setCurrentTabs={() => {}} />,
      "/datasets/d1?stab=evals",
    );
    await vi.waitFor(() =>
      expect(
        screen.queryByRole("tab", { name: "Human review" }),
      ).not.toBeInTheDocument(),
    );
    expect(screen.getByRole("tab", { name: "Prompt" })).toBeInTheDocument();
  });
});

describe("dataset comparison", () => {
  const common = {
    selectedDatasets: ["d1", "d2"],
    selectedDatasetData: ["First", "Second"],
    commonColumn: ["input"],
    baseColumn: "input",
  };
  const compareStats = (result) =>
    mocks.post.mockResolvedValue({ data: { status: true, result } });

  it("shows the evals of every dataset and their average", async () => {
    // null: an eval kind without figures, as v1.68.0 answers it.
    compareStats({
      d1: [passFail(50, 1, 1), score(70), rating(4.2), null],
      d2: [passFail(100, 2, 0), score(80), rating(3.2), null],
    });
    mount(<DatasetCompareEvalSummary {...common} isCompare />);

    expect(await screen.findByText("50%")).toBeInTheDocument();
    ["100%", "70%", "80%", "4.2", "3.2"].forEach((text) =>
      expect(screen.getByText(text)).toBeInTheDocument(),
    );
    expect(mocks.radar.map((s) => s.value)).toEqual([
      [50, 70, 4.2],
      [100, 80, 3.2],
    ]);
    // The mean of the two datasets heads each card.
    expect(screen.getByTestId("eval-header-average")).toHaveTextContent("75%");
    expect(screen.getByText("3.7")).toBeInTheDocument();
  });

  it("does not call a dataset without scored rows 0%", async () => {
    compareStats({
      d1: [passFail(50, 1, 1)],
      d2: [passFail(null)],
    });
    mount(<DatasetCompareEvalSummary {...common} isCompare />);
    expect(await screen.findByText("Unknown")).toBeInTheDocument();
    expect(screen.queryByText("0%")).not.toBeInTheDocument();
    expect(screen.getByTestId("eval-header-average")).toHaveTextContent("50%");
  });

  // get_choices_stats: every choice of the template has a share; {} without a
  // scored row.
  const choices = (shares) => ({
    name: "tone",
    total_choices_avg: shares,
    result: Object.keys(shares).length
      ? [{ name: "Tone", total_cells: 3, output: shares }]
      : [],
    output_type: "choices",
    id: "template-choices",
  });

  it("draws the shares of a choices eval and names the top choice of all datasets", async () => {
    compareStats({
      d1: [choices({ bad: 33.33, good: 66.67 })],
      d2: [choices({ bad: 100, good: 0 })],
    });
    mount(<DatasetCompareEvalSummary {...common} isCompare />);
    expect(await screen.findByText("bad")).toBeInTheDocument();
    expect(screen.queryByText("good")).not.toBeInTheDocument();
    expect(mocks.donut).toEqual([33.33, 66.67]);
  });

  it("names the top choice when the first dataset has no scored row", async () => {
    compareStats({
      d1: [choices({})],
      d2: [choices({ bad: 0, good: 100 })],
    });
    mount(<DatasetCompareEvalSummary {...common} isCompare />);
    expect(await screen.findByText("good")).toBeInTheDocument();
  });

  it("shows one dataset of the comparison", async () => {
    compareStats({ d1: [passFail(50, 1, 1), rating(4.2)], d2: [] });
    mount(
      <DatasetCompareEvalSummary
        {...common}
        isCompare={false}
        currentDataset="d1"
        selectedIndex={0}
      />,
    );
    expect(await screen.findByText("50 %")).toBeInTheDocument();
    expect(screen.getAllByText("4.2")).toHaveLength(2);
  });

  it("shows tokens, response time and cost of every dataset", async () => {
    compareStats({
      d1: promptStats(2000),
      d2: promptStats(600, { avg_tokens: 30, avg_cost: 0.5 }),
    });
    mount(<DatasetComparePromptSummary {...common} isCompare />);
    expect(await screen.findByText("2000ms")).toBeInTheDocument();
    ["600ms", "120.5", "30", "$0.0012", "$0.5"].forEach((text) =>
      expect(screen.getByText(text)).toBeInTheDocument(),
    );
    expect(screen.queryByText("unknown")).not.toBeInTheDocument();
  });

  it("shows the prompt figures of one dataset of the comparison", async () => {
    compareStats({ d1: promptStats(2000), d2: promptStats(null) });
    mount(
      <DatasetComparePromptSummary
        {...common}
        isCompare={false}
        currentDataset="d2"
        selectedIndex={1}
      />,
    );
    expect(await screen.findByText("unknown")).toBeInTheDocument();
    expect(screen.getByText("120.5")).toBeInTheDocument();
    expect(screen.queryByText("2000ms")).not.toBeInTheDocument();
  });

  // compare-stats of datasets without an eval, and without a prompt column.
  const noPrompts = { avg_tokens: 0, avg_cost: 0, avg_time: null, prompts: [] };
  it.each([
    ["evaluation", DatasetCompareEvalSummary, []],
    ["prompt", DatasetComparePromptSummary, noPrompts],
  ])(
    "says that %s results are missing, not common columns",
    async (kind, Summary, none) => {
      compareStats({ d1: none, d2: none });
      const { unmount } = mount(<Summary {...common} isCompare />);
      expect(
        await screen.findByText(`No ${kind} results to compare`),
      ).toBeInTheDocument();
      expect(screen.queryByText(/no common columns/i)).not.toBeInTheDocument();
      unmount();

      mount(
        <Summary
          {...common}
          isCompare={false}
          currentDataset="d2"
          selectedIndex={1}
        />,
      );
      expect(
        await screen.findByText(`No ${kind} results for this dataset`),
      ).toBeInTheDocument();
    },
  );

  // A composite or numeric evaluation has results but no figures here, so
  // running one again is no advice. compare-stats leaves it out; v1.68.0
  // answered null for it.
  it.each([
    [true, []],
    [false, []],
    [true, [null]],
    [false, [null]],
  ])(
    "names the kinds of evaluation it covers when none has figures (compare: %s, %j)",
    async (isCompare, none) => {
      compareStats({ d1: none, d2: none });
      mount(
        <DatasetCompareEvalSummary
          {...common}
          isCompare={isCompare}
          currentDataset="d1"
          selectedIndex={0}
        />,
      );
      expect(
        await screen.findByText(/^Pass\/fail, score and choice evaluations/),
      ).toBeInTheDocument();
      expect(screen.queryByText(/Run an evaluation/)).not.toBeInTheDocument();
    },
  );

  it.each([
    ["evaluations", DatasetCompareEvalSummary],
    ["prompts", DatasetComparePromptSummary],
  ])("does not call a failed read of the %s empty", async (label, Summary) => {
    mocks.post.mockRejectedValue({ statusCode: 500 });
    mount(<Summary {...common} isCompare />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      `Unable to load ${label} summary evidence.`,
    );
    expect(screen.queryByText(/results to compare/)).not.toBeInTheDocument();
  });
});
