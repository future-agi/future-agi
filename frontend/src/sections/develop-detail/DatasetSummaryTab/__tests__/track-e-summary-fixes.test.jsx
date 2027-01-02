/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

const mocks = vi.hoisted(() => ({
  role: "Owner",
  evalsData: [],
  splits: [{ id: "split-1", name: "hard" }],
  urlState: { stab: "evals", ssplit: ["split-1"], sfilter: [] },
}));

vi.mock("react-router", () => ({
  useParams: () => ({ dataset: "ds-1" }),
}));
vi.mock("react-router-dom", () => ({
  useSearchParams: () => [new URLSearchParams(), vi.fn()],
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: mocks.role }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/launch/launchSwitch", () => ({
  isSurfaceShown: () => true,
}));
vi.mock("src/sections/develop-detail/DataTab/dataAccessGate", () => ({
  isDevelopEndpointOffered: () => true,
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useGetDatasetDetail: () => ({ data: { column_config: [] } }),
}));
vi.mock("src/sections/common/ux/viewState", () => ({
  useViewUrlState: () => [mocks.urlState, vi.fn()],
}));
vi.mock("src/sections/common/ux/useFabGutter", () => ({
  FAB_GUTTER_PB: 0,
}));
vi.mock("../summaryApi", () => ({
  camelizeKeys: (x) => x,
  flattenEvalStats: () => [],
  useAnnotationSummary: () => ({ data: null, isLoading: false, isError: false }),
  useEvalStats: () => ({ data: mocks.evalsData, isError: false }),
  useSummarySplits: () => ({ splits: mocks.splits, isLoaded: true }),
}));
vi.mock("../EvalsCard/EvalsCard", () => ({
  default: () => <div data-testid="evals-card-stub" />,
}));
vi.mock("../PromptCard", () => ({ default: () => null }));
vi.mock("../HumanReviewTab", () => ({ default: () => null }));
vi.mock("../DatasetVerdictCard", () => ({ default: () => null }));
vi.mock("../SummaryClassificationCard", () => ({ default: () => null }));
vi.mock("../FilterSummary", () => ({
  default: () => <div data-testid="filter-summary-stub" />,
}));
vi.mock("../SplitSelect", () => ({
  default: ({ value }) => (
    <div data-testid="split-select-stub">{value.join(",")}</div>
  ),
}));
vi.mock("../ChartsContainer/RedarChart", () => ({
  default: () => <div data-testid="radar-chart" />,
}));
vi.mock("../ChartsContainer/ColumnBarChart", () => ({
  default: () => <div data-testid="bar-chart" />,
}));
vi.mock("../ChartsContainer/DonutChart", () => ({
  default: () => <div data-testid="donut-chart" />,
}));
vi.mock("../ChartsContainer/StackBarChart", () => ({
  default: () => <div data-testid="stack-chart" />,
}));
vi.mock("../ChartsContainer/AreaChartWrapper", () => ({
  default: () => <div data-testid="area-chart" />,
}));
vi.mock("../CriticalIssues", () => ({ default: () => null }));
vi.mock("../dsEvalsLayout", () => ({
  useDsEvalsLayout: () => ({ columns: [] }),
}));
vi.mock("src/sections/common/ux/oneview/ColumnsMenu", () => ({
  default: () => null,
}));

import EmptyCard from "../EmptyCard";
import AnnotationCard from "../AnnotationCard";
import DatasetSummaryTab from "../DatasetSummaryTab";
import EvalsCardGraphs from "../EvalsCard/EvalsCardGraphs";
import { OutputTypes } from "src/sections/common/DevelopCellRenderer/CellRenderers/cellRendererHelper";

const theme = createTheme({ palette: palette("light") });
const wrap = (ui) => render(<ThemeProvider theme={theme}>{ui}</ThemeProvider>);

beforeEach(() => {
  mocks.role = "Owner";
  mocks.evalsData = [];
  mocks.urlState = { stab: "evals", ssplit: ["split-1"], sfilter: [] };
});
afterEach(() => cleanup());

describe("Track E Summary Tab fixes", () => {
  it("EmptyCard honors explicit showAction even with datasetId and routes to data tab", () => {
    const setCurrentTab = vi.fn();
    const action = vi.fn();
    wrap(
      <EmptyCard
        tab="evaluations"
        datasetId="ds-1"
        showAction
        setCurrentTab={setCurrentTab}
        action={action}
        title="No evaluations added"
      />,
    );
    const btn = screen.getByRole("button", { name: "Add evaluations" });
    expect(btn).toBeEnabled();
    fireEvent.click(btn);
    expect(setCurrentTab).toHaveBeenCalledWith("data");
    expect(action).toHaveBeenCalledTimes(1);
  });

  it("AnnotationCard empty state routes to data tab instead of dead annotations tab", () => {
    const setCurrentTab = vi.fn();
    mocks.role = "Viewer";
    wrap(
      <AnnotationCard
        datasetId="ds-1"
        setCurrentTab={setCurrentTab}
        summary={{ header: {}, annotators: [], labels: [] }}
      />,
    );
    const btn = screen.getByRole("button", { name: "Go to data" });
    expect(btn).toBeEnabled();
    fireEvent.click(btn);
    expect(setCurrentTab).toHaveBeenCalledWith("data");
  });

  it("DatasetSummaryTab keeps SplitSelect visible when a selected split has 0 eval stats", () => {
    mocks.evalsData = [];
    mocks.urlState = { stab: "evals", ssplit: ["split-1"], sfilter: [] };
    wrap(<DatasetSummaryTab setCurrentTabs={vi.fn()} />);
    const splitSelect = screen.getByTestId("split-select-stub");
    expect(splitSelect).toBeVisible();
  });

  it("EvalsCardGraphs aligns radar suffix with filtered radarItems when choices precede numeric evals", () => {
    const data = [
      {
        id: "eval-choice",
        name: "Category",
        output_type: "choices",
        isVisible: true,
        total_choices_avg: 80,
        result: [{ output: { A: 4, B: 1 } }],
      },
      {
        id: "eval-hidden",
        name: "Hidden Score",
        output_type: "score",
        isVisible: false,
        total_avg: 99,
        result: [],
      },
      {
        id: "eval-num",
        name: "Latency",
        output_type: OutputTypes.NUMERIC,
        isVisible: true,
        total_avg: 42,
        is_numeric_eval: true,
        is_numeric_eval_percentage: false,
        result: [],
      },
      {
        id: "eval-pf",
        name: "Pass Check",
        output_type: "Pass/Fail",
        isVisible: true,
        total_pass_rate: 80,
        result: [{ total_cells: 10, output: { pass_count: 8, fail_count: 2 } }],
      },
    ];
    wrap(
      <EvalsCardGraphs
        data={data}
        isPending={false}
        isLoading={false}
        showCriticalIssues={false}
      />,
    );
    // Index 0 in radar is Latency (numeric, no %); index 1 is Pass Check (%).
    expect(screen.getByTestId("radar-eval-summary-0")).toHaveTextContent(/^42$/);
    expect(screen.getByTestId("radar-eval-summary-1")).toHaveTextContent(
      /^80 %$/,
    );
  });
});
