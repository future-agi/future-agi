import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock(
  "src/sections/develop-detail/Common/SingleImageViewer/SingleImageContext",
  () => ({
    useSingleImageViewContext: () => ({ setImageUrl: vi.fn() }),
  }),
);

vi.mock("src/hooks/use-row-hover", () => ({
  useRowHover: () => ({ isRowHovered: false, cellRef: { current: null } }),
}));

vi.mock(
  "src/sections/common/DevelopCellRenderer/CellRenderers/RunningSkeletonRenderer",
  () => ({
    default: ({ originType }) => (
      <div data-testid="running-skeleton" data-origin-type={originType} />
    ),
  }),
);

vi.mock(
  "src/sections/common/DevelopCellRenderer/CellRenderers/JsonCellRenderer",
  () => ({
    default: ({ value }) => (
      <div data-testid="json-cell">{JSON.stringify(value)}</div>
    ),
  }),
);

import { getColumnConfig } from "../common";
import { canTranslateCell } from "src/sections/common/Collab/fieldCollabModel";
import CustomCellRender from "src/sections/common/DevelopCellRenderer/CustomCellRender";
import {
  getColDefCol,
  getColDefDataType,
  getColDefOriginType,
} from "src/utils/ag-grid-coldef";

function renderWithQuery(ui) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
}

describe("DataTab colDef.context metadata integration", () => {
  it("stores col, dataType, and originType under colDef.context and preserves helper reads", () => {
    const colDef = getColumnConfig({
      eachCol: {
        id: "col-text-1",
        name: "Prompt",
        data_type: "text",
        origin_type: "user",
        is_user_data: true,
        is_frozen: false,
        is_visible: true,
      },
      queryClient: new QueryClient(),
      dataset: { id: "ds-1", name: "Dataset 1" },
    });

    expect(colDef.col).toBeUndefined();
    expect(colDef.dataType).toBeUndefined();
    expect(colDef.originType).toBeUndefined();
    expect(getColDefDataType(colDef)).toBe("text");
    expect(getColDefOriginType(colDef)).toBe("user");
    expect(getColDefCol(colDef)?.id).toBe("col-text-1");

    // Legacy top-level colDefs still resolve through the shared helpers.
    const legacy = {
      col: { id: "legacy-1" },
      dataType: "json",
      originType: "evaluation",
    };
    expect(getColDefCol(legacy)?.id).toBe("legacy-1");
    expect(getColDefDataType(legacy)).toBe("json");
    expect(getColDefOriginType(legacy)).toBe("evaluation");
  });

  it("enables canTranslateCell for user text columns and blocks evaluation columns", () => {
    const userTextColDef = getColumnConfig({
      eachCol: {
        id: "col-user-text",
        name: "Input",
        data_type: "text",
        origin_type: "user",
        is_user_data: true,
        is_visible: true,
      },
      queryClient: new QueryClient(),
      dataset: { id: "ds-1" },
    });
    const evalTextColDef = getColumnConfig({
      eachCol: {
        id: "col-eval-text",
        name: "Eval",
        data_type: "text",
        origin_type: "evaluation",
        is_user_data: true,
        is_visible: true,
      },
      queryClient: new QueryClient(),
      dataset: { id: "ds-1" },
    });

    expect(canTranslateCell(userTextColDef, "こんにちは世界")).toBe(
      true,
    );
    expect(canTranslateCell(evalTextColDef, "こんにちは世界")).toBe(
      false,
    );
  });

  it("renders CustomCellRender RUNNING and JSON cells from getColumnConfig without crashing", () => {
    const runningColDef = getColumnConfig({
      eachCol: {
        id: "col-eval-run",
        name: "Score",
        data_type: "text",
        origin_type: "evaluation",
        is_visible: true,
      },
      queryClient: new QueryClient(),
      dataset: { id: "ds-1" },
    });

    renderWithQuery(
      <CustomCellRender
        colDef={runningColDef}
        column={{ colId: "col-eval-run", colDef: runningColDef }}
        data={{
          row_id: "row-1",
          "col-eval-run": { status: "RUNNING", cell_value: null },
        }}
        value={null}
      />,
    );

    const skeleton = screen.getByTestId("running-skeleton");
    expect(skeleton.getAttribute("data-origin-type")).toBe("evaluation");

    const jsonColDef = getColumnConfig({
      eachCol: {
        id: "col-json-1",
        name: "Payload",
        data_type: "json",
        origin_type: "user",
        is_visible: true,
      },
      queryClient: new QueryClient(),
      dataset: { id: "ds-1" },
    });

    renderWithQuery(
      <CustomCellRender
        colDef={jsonColDef}
        column={{ colId: "col-json-1", colDef: jsonColDef }}
        data={{
          row_id: "row-2",
          "col-json-1": { status: "SUCCESS", cell_value: { ok: true } },
        }}
        value={{ ok: true }}
      />,
    );

    expect(screen.getByTestId("json-cell").textContent).toBe('{"ok":true}');
  });
});
