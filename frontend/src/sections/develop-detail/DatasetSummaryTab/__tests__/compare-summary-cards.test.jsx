/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  radar: vi.fn(),
  column: vi.fn(),
  donut: vi.fn(),
  stack: vi.fn(),
  area: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, post: (...args) => mocks.post(...args) },
  };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
// The cards and chartData.js are real; each chart records the props it gets.
vi.mock("../ChartsContainer/RedarChart", () => ({
  default: (props) => {
    mocks.radar(props);
    return null;
  },
}));
vi.mock("../ChartsContainer/ColumnBarChart", () => ({
  default: (props) => {
    mocks.column(props);
    return null;
  },
}));
vi.mock("../ChartsContainer/DonutChart", () => ({
  default: (props) => {
    mocks.donut(props);
    return null;
  },
}));
vi.mock("../ChartsContainer/StackBarChart", () => ({
  default: (props) => {
    mocks.stack(props);
    return null;
  },
}));
vi.mock("../ChartsContainer/AreaChartWrapper", () => ({
  default: (props) => {
    mocks.area(props);
    return null;
  },
}));

import DatasetCompareEvalSummary from "../DatasetCompareEvalSummary";
import DatasetComparePromptSummary from "../DatasetComparePromptSummary";
import { generateCompareEvalData } from "../chartData";

// The shapes that get_eval_stats and get_prompt_stats return.
const evalStats = ({ score, passRate, shares }) => [
  {
    id: "relevance",
    name: "Relevance",
    output_type: "score",
    total_avg: score,
    is_numeric_eval: true,
    is_numeric_eval_percentage: false,
    result: [
      {
        id: "relevance-metric",
        name: "Relevance",
        total_cells: 2,
        output: { p5: score, p100: score },
      },
    ],
  },
  {
    id: "safety",
    name: "Safety",
    output_type: "Pass/Fail",
    total_pass_rate: passRate,
    result: [
      {
        id: "safety-metric",
        name: "Safety",
        total_cells: 2,
        output: { pass: passRate, fail: 100 - passRate, error: 0, unknown: 0 },
      },
    ],
  },
  {
    id: "tone",
    name: "Tone",
    output_type: "choices",
    total_choices_avg: shares,
    result: [{ name: "Tone", total_cells: 2, output: shares }],
  },
];
const EVALS = {
  "ds-a": evalStats({
    score: 40,
    passRate: 50,
    shares: { warm: 75, cold: 25 },
  }),
  "ds-b": evalStats({
    score: 80,
    passRate: 100,
    shares: { warm: 10, cold: 90 },
  }),
};
const PROMPTS = {
  "ds-a": {
    avg_tokens: 120,
    avg_cost: 0.002,
    avg_time: 850.5,
    prompts: [
      {
        id: "answer-a",
        name: "Answer A",
        input_token: 100,
        output_token: 20,
        total_token: 120,
      },
    ],
  },
  "ds-b": {
    avg_tokens: 90,
    avg_cost: 0.001,
    avg_time: null,
    prompts: [
      {
        id: "answer-b",
        name: "Answer B",
        input_token: 60,
        output_token: 30,
        total_token: 90,
      },
    ],
  },
};

const compareProps = {
  isCompare: true,
  currentDataset: null,
  selectedDatasets: ["ds-a", "ds-b"],
  selectedIndex: null,
  commonColumn: ["input"],
  baseColumn: "input",
  selectedDatasetData: ["Dataset A", "Dataset B"],
};
const secondDatasetProps = {
  ...compareProps,
  isCompare: false,
  currentDataset: "ds-b",
  selectedIndex: 1,
};

const lastProps = (chart) => chart.mock.lastCall[0];

beforeEach(() => {
  Object.values(mocks).forEach((mock) => mock.mockReset());
});

describe("DatasetCompareEvalSummary", () => {
  beforeEach(() => {
    mocks.post.mockResolvedValue({ data: { status: true, result: EVALS } });
  });

  it("draws every evaluation of the compared datasets", async () => {
    render(<DatasetCompareEvalSummary {...compareProps} />);
    await waitFor(() => expect(mocks.area).toHaveBeenCalled());

    expect(lastProps(mocks.radar)).toEqual({
      data: [
        { name: "dataset_0", value: [40, 50] },
        { name: "dataset_1", value: [80, 100] },
      ],
      graphLabels: ["Relevance", "Safety"],
    });
    for (const total of ["40%", "50%", "80%", "100%"]) {
      expect(screen.getByText(total)).toBeInTheDocument();
    }
    expect(lastProps(mocks.area).headerData).toEqual({
      name: "Relevance",
      average: 60,
      isNumericEval: true,
      isNumericEvalPercentage: false,
    });
    expect(lastProps(mocks.stack).headerData).toMatchObject({
      name: "Safety",
      average: 75,
    });
    expect(lastProps(mocks.donut).headerData).toMatchObject({
      name: "Tone",
      average: { warm: 75, cold: 25 },
    });
    for (const chart of [mocks.area, mocks.stack, mocks.donut]) {
      const datasets = lastProps(chart).data.map((item) => item.datasetId);
      expect(datasets).toEqual(["ds-a", "ds-b"]);
    }
  });

  it("draws the evaluations of one selected dataset", async () => {
    render(<DatasetCompareEvalSummary {...secondDatasetProps} />);
    await waitFor(() => expect(mocks.area).toHaveBeenCalled());

    expect(lastProps(mocks.column)).toEqual({
      data: [{ value: [80, 100] }],
      graphLabels: ["Relevance", "Safety"],
    });
    expect(lastProps(mocks.area).headerData.average).toBe(80);
    expect(lastProps(mocks.stack).headerData.average).toBe(100);
    expect(lastProps(mocks.donut).headerData.average).toEqual({
      warm: 10,
      cold: 90,
    });
  });
});

describe("DatasetComparePromptSummary", () => {
  beforeEach(() => {
    mocks.post.mockResolvedValue({ data: { status: true, result: PROMPTS } });
  });

  it("shows the averages of every compared dataset", async () => {
    render(<DatasetComparePromptSummary {...compareProps} />);

    expect(await screen.findByText("120")).toBeInTheDocument();
    for (const average of ["90", "850.5ms", "0.002$", "0.001$"]) {
      expect(screen.getByText(average)).toBeInTheDocument();
    }
    // Only the second dataset's response time has no value.
    expect(screen.getAllByText("unknown")).toHaveLength(1);
  });

  it("shows the averages of one selected dataset", async () => {
    render(<DatasetComparePromptSummary {...secondDatasetProps} />);

    expect(await screen.findByText("90")).toBeInTheDocument();
    expect(screen.getByText("0.001$")).toBeInTheDocument();
    expect(screen.getAllByText("unknown")).toHaveLength(1);
    expect(screen.queryByText("120")).not.toBeInTheDocument();
  });
});

describe.each([
  ["evaluation", DatasetCompareEvalSummary, EVALS],
  ["run_prompt", DatasetComparePromptSummary, PROMPTS],
])("%s stats request", (statType, Card, result) => {
  it.each([
    ["another compared dataset", { selectedDatasets: ["ds-a", "ds-c"] }],
    ["another base column", { baseColumn: "question" }],
  ])("is sent again for %s", async (_, change) => {
    mocks.post.mockResolvedValue({ data: { status: true, result } });
    const { rerender } = render(<Card {...compareProps} />);
    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));

    rerender(<Card {...compareProps} {...change} />);

    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(2));
    const next = { ...compareProps, ...change };
    expect(mocks.post.mock.lastCall[1]).toMatchObject({
      dataset_ids: next.selectedDatasets.slice(1),
      base_column_name: next.baseColumn,
      stat_type: statType,
    });
  });
});

describe("generateCompareEvalData", () => {
  const score = (total) => [
    { id: "relevance", output_type: "score", total_avg: total, result: [] },
  ];

  it("averages the datasets that have a total, to two decimals", () => {
    const [merged] = generateCompareEvalData({
      "ds-a": score(33.33),
      "ds-b": score(66.67),
      "ds-c": score(50.02),
      "ds-d": score(null),
    });

    expect(merged.average).toBe(50.01);
  });

  it("has no average when no dataset has a total", () => {
    const [merged] = generateCompareEvalData({
      "ds-a": score(null),
      "ds-b": score(null),
    });

    expect(merged.average).toBeNull();
  });
});
