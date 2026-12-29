import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, describe, expect, it, vi } from "vitest";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";
import { rulesOf } from "src/utils/__tests__/styleRules";

// Compare datasets, Data tab: the page renders for real with the real tab
// bar (DevelopBar) and the real compare toolbar (CompareDataRightSection);
// the Run evaluation drawer is a probe that shows its title while open.
const { Null } = vi.hoisted(() => ({ Null: () => null }));

vi.mock("../DevelopBar/DatasetHeaderBar", () => ({ default: Null }));
vi.mock("../DatasetsSelectRow", () => ({ default: Null }));
vi.mock("../CompareDatasetDrawer", () => ({ default: Null }));
vi.mock("../BaseColumnsDrawer", () => ({ default: Null }));
vi.mock("../RunPrompt/RunPrompt", () => ({ default: Null }));
vi.mock("../Optimization/RunOptimization", () => ({ default: Null }));
vi.mock("../OptimizationTab/OptimizeTab", () => ({ default: Null }));
vi.mock("../Evaluation/EditEvaluation", () => ({ default: Null }));
vi.mock("../ExperimentTab/ExperimentTab", () => ({ default: Null }));
vi.mock("../ExperimentTabClassic/ExperimentTabSwitch", () => ({
  default: Null,
}));
vi.mock("../ExperimentTabClassic/ExperimentTabHeaderSwitch", () => ({
  default: Null,
}));
vi.mock("../ExperimentTab/ExperimentTabHeader", () => ({ default: Null }));
vi.mock("../DevelopBarRightSection/DevelopDataRightSection", () => ({
  default: Null,
}));
vi.mock("../DevelopBarRightSection/DevelopExperimentRightSection", () => ({
  default: Null,
}));
vi.mock("../DevelopBarRightSection/CompareSummaryRightSection", () => ({
  default: Null,
}));
vi.mock("../DevelopBarRightSection/ColumnMenu", () => ({ default: Null }));
vi.mock("../DevelopBarRightSection/DevelopBarLeftSection", () => ({
  default: Null,
}));
vi.mock("../DatasetSummaryTab/DatasetSummaryTab", () => ({ default: Null }));
vi.mock("../DatasetSummaryTab/CompareSummaryTab", () => ({ default: Null }));
vi.mock("../AddColumn/AddColumnApiCall/AddColumnApiCall", () => ({
  default: Null,
}));
vi.mock("../AddColumn/ExtractEntities/ExtractEntities", () => ({
  default: Null,
}));
vi.mock("../AddColumn/Classification/Classification", () => ({
  default: Null,
}));
vi.mock("../AddColumn/ExecuteCode/ExecuteCode", () => ({ default: Null }));
vi.mock("../AddColumn/ExtractJsonKey/ExtractJsonKey", () => ({
  default: Null,
}));
vi.mock("../AddColumn/Retrieval/Retrieval", () => ({ default: Null }));
vi.mock("../AddColumn/ConditionalNode/ConditionalNodeV2", () => ({
  default: Null,
}));
vi.mock("../DataTab/CompareData", () => ({
  default: () => <div data-testid="compare-grid" />,
}));
vi.mock("../DataTab/DevelopDataV2", () => ({ default: Null }));
vi.mock("../DataTab/DevelopEvaluationDrawer", () => ({ default: Null }));
vi.mock("../DataTab/Versions/PendingChangesGate", () => ({ default: Null }));
vi.mock("../Experiment/RunExperiment", () => ({ default: Null }));
vi.mock("../Evaluation/RunCompareEvaluation", () => {
  function RunCompareEvaluationProbe({ open, onClose }) {
    if (!open) return null;
    return (
      <div role="dialog" aria-label="Run evaluation">
        <h2>Run evaluation</h2>
        <button type="button" onClick={onClose}>
          Close
        </button>
      </div>
    );
  }
  RunCompareEvaluationProbe.propTypes = {
    open: PropTypes.bool,
    onClose: PropTypes.func,
  };
  return { default: RunCompareEvaluationProbe };
});
vi.mock("../DevelopDetailProvider", () => ({
  default: ({ children }) => children,
}));
vi.mock("../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("src/pages/dashboard/Develop/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    diffMode: false,
    handleToggleDiffMode: vi.fn(),
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/tabs/tab-svg-icon", () => ({ default: Null }));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({
    data: [{ datasetId: "ds-1", name: "Golden set" }],
    isLoading: false,
  }),
}));
vi.mock("src/api/develop/dataset-compare", () => ({
  useDeleteCompare: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), get: vi.fn() },
  endpoints: { annotation: {}, develop: { experiment: {} }, dataset: {} },
}));

const { default: DevelopDetailView } = await import("../DevelopDetailView");
const { default: DevelopBar } = await import("../DevelopBar/DevelopBar");

const original = window.matchMedia;
afterEach(() => {
  cleanup();
  window.matchMedia = original;
});

function renderCompare(tab = "data") {
  const client = new QueryClient();
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <MemoryRouter
          initialEntries={[
            {
              pathname: "/dashboard/develop/ds-1",
              search: `?tab=${tab}`,
              state: {
                isCompare: true,
                baseColumn: "question",
                selectedDatasets: ["ds-1", "ds-2"],
                selectedDatasetsValues: ["Golden set", "Prod sample"],
              },
            },
          ]}
        >
          <Routes>
            <Route
              path="/dashboard/develop/:dataset"
              element={<DevelopDetailView />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

const settle = () =>
  act(async () => {
    await new Promise((r) => setTimeout(r, 20));
  });

describe("compare datasets Data tab offers Run evaluation", () => {
  it.each([390, 1440])(
    "at %i px the Data tab shows Evaluate and it opens the Run evaluation drawer",
    async (width) => {
      installViewport(width);
      renderCompare("data");
      await settle();
      expect(screen.getByTestId("compare-grid")).toBeInTheDocument();
      expect(screen.queryByRole("dialog", { name: "Run evaluation" })).toBe(
        null,
      );
      const evaluate = screen.getByRole("button", { name: "Evaluate" });
      expect(evaluate).toBeEnabled();
      fireEvent.click(evaluate);
      const drawer = await screen.findByRole("dialog", {
        name: "Run evaluation",
      });
      expect(
        within(drawer).getByRole("heading", { name: "Run evaluation" }),
      ).toBeInTheDocument();
      fireEvent.click(within(drawer).getByRole("button", { name: "Close" }));
      expect(screen.queryByRole("dialog", { name: "Run evaluation" })).toBe(
        null,
      );
    },
  );

  it.each([390, 1440])(
    "at %i px the compare toolbar keeps its columns, diff and download controls",
    async (width) => {
      installViewport(width);
      renderCompare("data");
      await settle();
      expect(
        screen.getByRole("button", { name: "Choose columns" }),
      ).toBeInTheDocument();
      expect(screen.getByText("Show Diff")).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Download comparison" }),
      ).toBeInTheDocument();
    },
  );

  it("on a phone the tab strip and the compare toolbar wrap onto separate lines", async () => {
    installViewport(390);
    renderCompare("data");
    await settle();
    const toolbar = screen
      .getByRole("button", { name: "Evaluate" })
      .closest("[data-compare-toolbar]");
    expect(toolbar).not.toBeNull();
    expect(rulesOf(toolbar).base["flex-wrap"]).toBe("wrap");
    expect(rulesOf(toolbar.parentElement).base["flex-wrap"]).toBe("wrap");
  });

  it("at 1440 px the tab strip and the compare toolbar share one row", async () => {
    installViewport(1440);
    renderCompare("data");
    await settle();
    const toolbar = screen
      .getByRole("button", { name: "Evaluate" })
      .closest("[data-compare-toolbar]");
    expect(toolbar).not.toBeNull();
    expect(rulesOf(toolbar).base["flex-wrap"]).toBeUndefined();
    expect(rulesOf(toolbar).base.height).toBe("30px");
    const row = toolbar.parentElement;
    expect(rulesOf(row).base["flex-wrap"]).toBeUndefined();
    expect(rulesOf(row).base["justify-content"]).toBe("space-between");
    expect(within(row).getByRole("tab", { name: "Data" })).toBeInTheDocument();
  });

  it("Evaluate belongs to the Data tab and leaves with it on Summary", async () => {
    installViewport(1440);
    renderCompare("data");
    await settle();
    expect(
      screen.getByRole("button", { name: "Evaluate" }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "Summary" }));
    await settle();
    expect(screen.queryByRole("button", { name: "Evaluate" })).toBe(null);
  });
});

describe("the tab bar carries the toolbar only on the compare Data tab", () => {
  function renderBar({ isCompareDataset, currentTab }) {
    const client = new QueryClient();
    return render(
      <QueryClientProvider client={client}>
        <DevelopBar
          isCompareDataset={isCompareDataset}
          currentTab={currentTab}
          setCurrentTab={vi.fn()}
          rowSelected={[]}
          setRowSelected={vi.fn()}
          tabRef={{ current: null }}
          rightSection={<div data-testid="bar-right-section" />}
        />
      </QueryClientProvider>,
    );
  }

  it.each([390, 1440])(
    "at %i px a single dataset's Data tab keeps its toolbar off the tab row",
    (width) => {
      installViewport(width);
      const { container } = renderBar({
        isCompareDataset: false,
        currentTab: "data",
      });
      expect(screen.queryByTestId("bar-right-section")).toBe(null);
      // The tab row keeps its one-line style: nothing to wrap onto it.
      const row = container.firstChild.firstChild;
      expect(
        within(row).getByRole("tab", { name: "Data" }),
      ).toBeInTheDocument();
      expect(rulesOf(row).base["flex-wrap"]).toBeUndefined();
      expect(rulesOf(row).base["justify-content"]).toBe("space-between");
    },
  );

  it.each([390, 1440])(
    "at %i px the compare Summary tab keeps the tab row without the Data toolbar",
    (width) => {
      installViewport(width);
      renderBar({ isCompareDataset: true, currentTab: "summary" });
      expect(screen.queryByTestId("bar-right-section")).toBe(null);
    },
  );

  it.each([390, 1440])(
    "at %i px the compare Data tab puts its toolbar on the tab row",
    (width) => {
      installViewport(width);
      renderBar({ isCompareDataset: true, currentTab: "data" });
      expect(screen.getByTestId("bar-right-section")).toBeInTheDocument();
    },
  );
});
