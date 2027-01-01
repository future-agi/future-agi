/* eslint-disable react/prop-types -- stand-ins take the real components' props */
// Original results view: a run carries one letter, in its own column, in the
// column each evaluator has for it and in the row's drawer. Every prompt
// version is a group of its own, and the count began at A in each of them.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  EVAL_A_COLUMN_ID,
  EVAL_B_COLUMN_ID,
  EXPERIMENT_ID,
  OUTPUT_A_COLUMN_ID,
  OUTPUT_B_COLUMN_ID,
  columnConfigOnlyResponse,
  experimentDetailAgent,
  llmColumnConfig,
  rowsPageResponse,
} from "../../experiment-detail/__tests__/experiment-snake-case.fixtures";

const grid = vi.hoisted(() => ({ props: null }));
const axiosGet = vi.hoisted(() => vi.fn());

vi.mock("ag-grid-react", async () => {
  const { forwardRef } = await import("react");
  return {
    AgGridReact: forwardRef(function MockGrid(props, _ref) {
      if (props.columnDefs?.some((c) => c.children)) grid.props = props;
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
  default: () => null,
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
vi.mock("src/sections/common/DatapointCard", () => ({
  default: ({ column }) => <p>{column.headerName}</p>,
}));
vi.mock(
  "src/sections/develop-detail/DataTab/AddEvaluationFeeback/AddEvaluationFeeback",
  () => ({ default: () => null }),
);

import ClassicExperimentDataView from "../ExperimentData/ClassicExperimentDataView";
import ExperimentDataView from "../ExperimentData/ExperimentDataView";
import ExperimentDetailDrawerContent from "../ExperimentData/ExperimentDetailDrawerContent";

// The server's columns with each run's prompt version as its own group
// (views/experiments.py, exp_dataset_group_map).
const twoVersions = llmColumnConfig.map((col) =>
  col.id === OUTPUT_B_COLUMN_ID
    ? {
        ...col,
        group: {
          ...col.group,
          id: "0e1f2a3b-4c5d-4e6f-9a0b-1c2d3e4f5a62",
          name: "support-reply_v4",
        },
      }
    : col,
);

const withClient = (ui) => (
  <QueryClientProvider
    client={
      new QueryClient({
        defaultOptions: {
          queries: { retry: false },
          mutations: { retry: false },
        },
      })
    }
  >
    {ui}
  </QueryClientProvider>
);

const headOf = (id) => {
  const child = grid.props.columnDefs
    .flatMap((c) => c.children ?? [])
    .find((c) => c.col.id === id);
  const { head, index } = child.headerComponentParams;
  return [head, index];
};

afterEach(() => {
  cleanup();
  grid.props = null;
});

describe.each([
  ["ClassicExperimentDataView", ClassicExperimentDataView],
  ["ExperimentDataView", ExperimentDataView],
])("the letters of the runs in %s", (_name, View) => {
  const show = async (columns) => {
    axiosGet.mockResolvedValue({
      data: columnConfigOnlyResponse(columns, "string"),
    });
    render(withClient(<View />));
    await waitFor(() => expect(grid.props).not.toBeNull());
  };

  it("differ between two prompt versions and match the evaluator's columns", async () => {
    await show(twoVersions);
    expect(headOf(OUTPUT_A_COLUMN_ID)).toEqual(["A", 1]);
    expect(headOf(OUTPUT_B_COLUMN_ID)).toEqual(["B", 2]);
    // The evaluator's columns stand by name, so run B comes first there.
    expect(headOf(EVAL_A_COLUMN_ID)).toEqual(["A", 1]);
    expect(headOf(EVAL_B_COLUMN_ID)).toEqual(["B", 2]);
  });

  it("count through two models of one prompt version, as before", async () => {
    await show(llmColumnConfig);
    expect(headOf(OUTPUT_B_COLUMN_ID)).toEqual(["A", 1]);
    expect(headOf(OUTPUT_A_COLUMN_ID)).toEqual(["B", 2]);
    expect(headOf(EVAL_B_COLUMN_ID)).toEqual(["A", 1]);
    expect(headOf(EVAL_A_COLUMN_ID)).toEqual(["B", 2]);
  });

  it("leave the scores of the expected answers without one", async () => {
    // A column of the dataset: it names no run (no `source_id`).
    const { source_id: _run, ...column } = llmColumnConfig.find(
      (c) => c.id === EVAL_A_COLUMN_ID,
    );
    const expected = {
      ...column,
      id: "0d1e2f3a-4b5c-4d6e-9f7a-8b9c0d1e2fff",
      name: "answer_relevance",
      dataset_id: llmColumnConfig[0].dataset_id,
    };
    await show([expected, ...twoVersions]);
    expect(headOf(expected.id)[0]).toBe("");
    expect(headOf(EVAL_A_COLUMN_ID)[0]).toBe("A");
    expect(headOf(EVAL_B_COLUMN_ID)[0]).toBe("B");
  });
});

describe("the letters in the row's drawer", () => {
  const lettersOf = (columns) => {
    const { container } = render(
      withClient(
        <ExperimentDetailDrawerContent
          onClose={vi.fn()}
          row={{ ...rowsPageResponse(columns).result.table[0], index: 0 }}
          columnConfig={columns}
          showDiff={false}
          setShowDiff={vi.fn()}
          handleToggleDiff={vi.fn()}
          handleFetchNextRow={vi.fn()}
          handleFetchPrevRow={vi.fn()}
          isPending={false}
          refreshGrid={vi.fn()}
          diffMode={false}
        />,
      ),
    );
    return [
      ...container.querySelectorAll('[data-testid="experiment-row-setup"]'),
    ].map((tr) => {
      const letter = tr
        .querySelector('[data-testid="experiment-row-letter"]')
        ?.textContent.trim();
      const name =
        tr.querySelector("td")?.querySelector("[title]")?.getAttribute("title") ??
        "";
      return letter ? `${letter} ${name}` : name;
    });
  };

  it("are the grid's", () => {
    expect(lettersOf(twoVersions)).toEqual([
      "expected_reply",
      "A support-reply_v3 · support-reply-gpt-4o",
      "B support-reply_v4 · support-reply-claude-sonnet-4",
    ]);
  });

  it("begin at A without an expected answer", () => {
    expect(lettersOf(twoVersions.slice(1))).toEqual([
      "A support-reply_v3 · support-reply-gpt-4o",
      "B support-reply_v4 · support-reply-claude-sonnet-4",
    ]);
  });

  it("follow the grid's order of two models", () => {
    lettersOf(llmColumnConfig);
    // Grid: claude is A, gpt-4o is B.
    const names = screen
      .getAllByText(/^support-reply-(claude-sonnet-4|gpt-4o)$/)
      .map((el) => el.textContent);
    expect(names).toEqual([
      "support-reply-claude-sonnet-4",
      "support-reply-gpt-4o",
    ]);
  });
});
