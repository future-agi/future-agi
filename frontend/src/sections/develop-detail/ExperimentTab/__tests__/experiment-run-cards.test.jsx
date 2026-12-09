// Experiments tab on a phone: one card per run with the name, the source
// badge, the headline metrics and an Open button, instead of a wide table.
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import ExperimentRunCards from "../ExperimentRunCards";

vi.mock("src/sections/common/RunSources/SourceLogo", () => ({
  default: () => null,
}));

const DATASET_ID = "7f3c0a11-0000-4000-8000-0000000000f2";

const run = (n, extra = {}) => ({
  run_id: `run-${n}`,
  dataset_id: DATASET_ID,
  experiment_id: `exp-${n}`,
  experiment_name: `nightly ${n}`,
  ordinal: n,
  label: `#${n}`,
  name: `#${n}`,
  status: "completed",
  kind: "execution",
  config: { kind: "upload" },
  success_rate: { passed: 3, total: 4 },
  progress: { done: 4 },
  metrics: {
    cost_usd: 0.4,
    latency_p50_s: 1.5,
    aggregates: {
      "eval:acc": { avg: 0.95 },
      "eval:lat": { avg: 711.85 },
      "eval:help": { avg: 0.72 },
    },
  },
  ...extra,
});

const DEFS = [
  {
    key: "eval:acc",
    name: "answer_correctness",
    kind: "eval",
    output_type: "pass_fail",
    higher_is_better: true,
  },
  {
    key: "eval:lat",
    name: "latency_ms",
    kind: "eval",
    output_type: "numeric",
    higher_is_better: false,
  },
  {
    key: "eval:help",
    name: "helpfulness",
    kind: "eval",
    output_type: "percentage",
    higher_is_better: true,
  },
];

const mount = (runs, onOpenRow = vi.fn(), context = null) => {
  render(
    <ThemeProvider theme={createTheme()}>
      <MemoryRouter>
        <ExperimentRunCards
          runs={runs}
          metricDefs={DEFS}
          context={context}
          datasetId={DATASET_ID}
          onOpenRow={onOpenRow}
        />
      </MemoryRouter>
    </ThemeProvider>,
  );
  return onOpenRow;
};

afterEach(cleanup);

describe("Experiments run cards", () => {
  it("shows one card per run, named", () => {
    mount([run(1), run(2)]);
    const cards = screen.getAllByTestId("experiment-run-card");
    expect(cards).toHaveLength(2);
    expect(cards[0]).toHaveTextContent("nightly 1");
    expect(cards[1]).toHaveTextContent("nightly 2");
  });

  it("puts the source badge on every upload run's card", () => {
    mount([run(1), run(2)]);
    for (const card of screen.getAllByTestId("experiment-run-card"))
      expect(within(card).getByTestId("run-source-badge")).toHaveTextContent(
        "Uploaded results · SDK",
      );
  });

  it("shows the headline success number", () => {
    mount([run(1)]);
    const card = screen.getByTestId("experiment-run-card");
    expect(within(card).getByText("Success rate")).toBeTruthy();
    expect(within(card).getByText("75.0%")).toBeTruthy();
  });

  it("shows time and per-task spend when the run has them", () => {
    mount([
      run(1, {
        config: { model: { name: "gpt-4o", provider: "openai" } },
        task_kind: "prompt",
      }),
    ]);
    const card = screen.getByTestId("experiment-run-card");
    expect(within(card).getByText("Median time")).toBeTruthy();
    expect(within(card).queryByText("Run time (p50)")).toBeNull();
    expect(within(card).getByText("Model cost per row")).toBeTruthy();
  });

  it("says a run has no score yet instead of leaving a blank", () => {
    mount([
      run(1, {
        success_rate: null,
        metrics: { aggregates: {} },
        status: "running",
      }),
    ]);
    expect(
      within(screen.getByTestId("experiment-run-card")).getByText(
        "Not scored yet",
      ),
    ).toBeTruthy();
  });

  it("opens the tapped run from its Open button", () => {
    const onOpenRow = mount([run(1), run(2)]);
    const cards = screen.getAllByTestId("experiment-run-card");
    fireEvent.click(within(cards[1]).getByRole("button", { name: "Open" }));
    expect(onOpenRow).toHaveBeenCalledTimes(1);
    expect(onOpenRow.mock.calls[0][0].run_id).toBe("run-2");
  });

  it("is not a table, so nothing scrolls sideways", () => {
    mount([run(1)]);
    expect(screen.queryByRole("grid")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("says there are no runs when the list is empty", () => {
    mount([]);
    expect(screen.getByText("No runs to show")).toBeTruthy();
  });

  it("shows a skeleton and no 'Not scored yet' while the numbers load", () => {
    mount(
      [run(1, { success_rate: null, metrics: { aggregates: {} } })],
      vi.fn(),
      { numbers: { loading: true } },
    );
    const card = screen.getByTestId("experiment-run-card");
    expect(within(card).getByTestId("run-card-loading")).toBeTruthy();
    expect(within(card).queryByText("Not scored yet")).toBeNull();
  });

  it("the loading skeleton has one block per metric (three), in the metric row's grid", () => {
    mount([run(1)], vi.fn(), { numbers: { loading: true } });
    const loading = screen.getByTestId("run-card-loading");
    expect(loading.children).toHaveLength(3);
    expect(
      getComputedStyle(loading).gridTemplateColumns.split(" "),
    ).toHaveLength(3);
  });

  it("lays the metrics in one row of three, with no empty cell", () => {
    mount([run(1)]);
    const row = screen.getByTestId("run-card-metrics");
    const cells = row.children.length;
    expect(cells).toBe(3);
    expect(getComputedStyle(row).gridTemplateColumns.split(" ")).toHaveLength(
      cells,
    );
  });

  it("shows the table's three metrics in the table's order, with no duplicate of the time", () => {
    mount([
      run(1, {
        config: { model: { name: "gpt-4o", provider: "openai" } },
        task_kind: "prompt",
      }),
    ]);
    const card = screen.getByTestId("experiment-run-card");
    const labels = within(card)
      .getAllByTestId("run-card-metric-label")
      .map((n) => n.textContent);
    expect(labels).toEqual([
      "Success rate",
      "Model cost per row",
      "Median time",
    ]);
    expect(within(card).queryByText("Latency")).toBeNull();
    expect(within(card).queryByText("Helpfulness")).toBeNull();
    expect(within(card).queryByText("711.85")).toBeNull();
    expect(within(card).getAllByText("1.5 s")).toHaveLength(1);
  });

  it("marks the best value of each metric with a medal and explains it once under the cards", () => {
    const cfg = {
      config: { model: { name: "gpt-4o", provider: "openai" } },
      task_kind: "prompt",
    };
    mount([
      run(1, {
        ...cfg,
        success_rate: { passed: 3, total: 4 },
        metrics: { cost_usd: 0.8, latency_p50_s: 2.5, aggregates: {} },
      }),
      run(2, {
        ...cfg,
        success_rate: { passed: 4, total: 4 },
        metrics: { cost_usd: 0.4, latency_p50_s: 1.5, aggregates: {} },
      }),
    ]);
    const [first, second] = screen.getAllByTestId("experiment-run-card");
    expect(within(first).queryAllByTestId("run-card-medal")).toHaveLength(0);
    expect(within(second).getAllByTestId("run-card-medal")).toHaveLength(3);
    expect(screen.getAllByTestId("run-cards-legend")).toHaveLength(1);
    expect(screen.getByTestId("run-cards-legend")).toHaveTextContent(
      "best value in each column",
    );
  });

  it("shows no medal and no legend for a single run", () => {
    mount([run(1)]);
    expect(screen.queryByTestId("run-card-medal")).toBeNull();
    expect(screen.queryByTestId("run-cards-legend")).toBeNull();
  });

  it("says Loading runs… above the cards while the numbers load", () => {
    mount([run(1)], vi.fn(), { numbers: { loading: true } });
    const line = screen.getByTestId("lb-loading-line-top");
    expect(line).toHaveTextContent("Loading runs…");
    const cards = screen.getByTestId("experiment-run-cards");
    expect(
      line.compareDocumentPosition(cards) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });
});
