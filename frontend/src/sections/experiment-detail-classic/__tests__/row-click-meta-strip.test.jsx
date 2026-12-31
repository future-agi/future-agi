/* eslint-disable react/prop-types -- stand-ins take the real components' props */
// Both classic experiment tables: a click on a cell's time, tokens and cost
// opens the row, as a click on its text does. Only their copy icon does not.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  EXPERIMENT_ID,
  ROW_1_ID,
  agentColumnConfig,
  columnConfigOnlyResponse,
  experimentDetailAgent,
} from "../../experiment-detail/__tests__/experiment-snake-case.fixtures";

const grid = vi.hoisted(() => ({ props: null }));
const axiosGet = vi.hoisted(() => vi.fn());

vi.mock("ag-grid-react", async () => {
  const { forwardRef } = await import("react");
  return {
    AgGridReact: forwardRef(function MockGrid(props, _ref) {
      grid.props = props;
      return null;
    }),
  };
});
vi.mock("react-router", async (original) => ({
  ...(await original()),
  useParams: () => ({ experimentId: EXPERIMENT_ID }),
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: axiosGet, post: vi.fn() },
}));
vi.mock("src/hooks/useGetExperimentDetails", () => ({
  useGetExperimentDetails: () => ({
    data: experimentDetailAgent,
    isLoading: false,
  }),
}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/hooks/use-wavesurfer-cache", () => ({
  default: () => ({ clearWaveSurferCache: vi.fn() }),
}));
vi.mock("../ExperimentBarRightSection/ExperimentBarDataRightSection", () => ({
  default: () => null,
}));
vi.mock("../ExperimentData/ExperimentDetailDrawer", () => ({
  default: ({ row }) => <div data-testid="open-row">{row?.row_id}</div>,
}));
vi.mock("../ExperimentData/ExperimentStatusBar", () => ({
  default: () => null,
}));
vi.mock("../ExperimentData/RenderCellRunningOptions", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/EvaluationDrawer/EvaluationDrawer", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/Evaluation/EditEvaluation", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/DataTab/EditColumnName", () => ({
  default: () => null,
}));
vi.mock("src/components/PdfPreviewDrawer", () => ({ default: () => null }));
vi.mock(
  "src/sections/common/DevelopCellRenderer/EvaluateCellRenderer/CompositeEvalDialog",
  () => ({ default: () => null }),
);
vi.mock("src/components/FormSearchField/FormSearchField", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => <i /> }));

import RenderMeta from "src/sections/common/DevelopCellRenderer/RenderMeta";
import ClassicExperimentDataView from "../ExperimentData/ClassicExperimentDataView";
import ExperimentDataView from "../ExperimentData/ExperimentDataView";

afterEach(cleanup);

describe.each([
  ["ClassicExperimentDataView", ClassicExperimentDataView],
  ["ExperimentDataView", ExperimentDataView],
])("a click on a cell's meta strip in %s", (_name, View) => {
  it("opens the row, except on the copy icon", async () => {
    axiosGet.mockResolvedValue({
      data: columnConfigOnlyResponse(agentColumnConfig, "string"),
    });
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <View />
        <RenderMeta
          originType="evaluation"
          meta={{ response_time_ms: 131, token_count: 14 }}
        />
      </QueryClientProvider>,
    );
    await waitFor(() =>
      expect(grid.props?.onRowClicked).toBeTypeOf("function"),
    );
    const click = (target) =>
      act(() =>
        grid.props.onRowClicked({
          event: { target },
          data: { row_id: ROW_1_ID },
          rowIndex: 0,
        }),
      );

    click(document.querySelector(".render-meta-copy i"));
    expect(screen.getByTestId("open-row")).toBeEmptyDOMElement();

    click(screen.getByText("131 ms"));
    expect(screen.getByTestId("open-row")).toHaveTextContent(ROW_1_ID);
  });
});
