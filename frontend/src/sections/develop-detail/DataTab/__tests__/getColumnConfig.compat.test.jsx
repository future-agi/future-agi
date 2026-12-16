import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mockAxiosPost = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    post: (...args) => mockAxiosPost(...args),
  },
  endpoints: {
    develop: {
      updateCellValue: (ds) => `/develop/${ds?.id || ds}/update-cell/`,
    },
  },
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: vi.fn(),
    useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
  };
});

vi.mock("src/sections/develop-detail/Common/SingleImageViewer/SingleImageContext", () => ({
  useSingleImageViewContext: () => ({ setImageUrl: vi.fn() }),
}));

vi.mock("src/hooks/use-row-hover", () => ({
  useRowHover: () => ({ isRowHovered: false, cellRef: { current: null } }),
}));

vi.mock("src/sections/common/DevelopCellRenderer/useIsCodeEvalColumn", () => ({
  useIsCodeEvalColumn: () => false,
}));

vi.mock("src/sections/common/DevelopCellRenderer/CellRenderers/JsonCellRenderer", () => ({
  default: ({ originType, value }) => (
    <div data-testid="json-cell-renderer" data-origin-type={originType}>
      {typeof value === "string" ? value : JSON.stringify(value)}
    </div>
  ),
}));

vi.mock("src/sections/common/DevelopCellRenderer/CellRenderers/RunningSkeletonRenderer", () => ({
  default: ({ originType }) => (
    <div data-testid="running-skeleton-renderer" data-origin-type={originType} />
  ),
}));

vi.mock("src/sections/common/DevelopCellRenderer/CellRenderers/ImageCellRenderer", () => ({
  default: ({ originType, value }) => (
    <div data-testid="image-cell-renderer" data-origin-type={originType}>
      {value}
    </div>
  ),
}));

vi.mock("../DoubleClickEditCell/EditImageZoom", () => ({
  default: ({ params }) => (
    <div data-testid="edit-image-zoom" data-type={params?.colDef?.dataType} />
  ),
}));

vi.mock("../DoubleClickEditCell/EditImages", () => ({
  default: () => <div data-testid="edit-images" />,
}));

vi.mock("../DoubleClickEditCell/EditFile", () => ({
  default: () => <div data-testid="edit-file" />,
}));

vi.mock("../DoubleClickEditCell/EditPersona", () => ({
  default: () => <div data-testid="edit-persona" />,
}));

vi.mock("src/components/custom-audio/AudioPlayerModal", () => ({
  default: () => <div data-testid="audio-player-modal" />,
}));

vi.mock("src/components/custom-dialog", () => ({
  // eslint-disable-next-line react/prop-types
  ClosableDialog: ({ open, children }) =>
    open ? <div data-testid="closable-dialog">{children}</div> : null,
}));

import CustomCellRender from "src/sections/common/DevelopCellRenderer/CustomCellRender";
import DoubleClickEditCell from "../DoubleClickEditCell/DoubleClickEditCell";
import { buildProperties } from "../DevelopFilters/DevelopFilterBox";
import { useEditCellStore } from "../../states";
import { getColumnConfig, onCellValueChangedWrapper } from "../common";

const makeColDef = (eachCol) =>
  getColumnConfig({
    eachCol,
    children: undefined,
    queryClient: { invalidateQueries: vi.fn() },
    dataset: { id: "ds-1", name: "Test dataset" },
    getWaveSurferInstance: vi.fn(),
    storeWaveSurferInstance: vi.fn(),
    removeWaveSurferInstance: vi.fn(),
    updateWaveSurferInstance: vi.fn(),
  });

describe("getColumnConfig colDef compatibility", () => {
  beforeEach(() => {
    mockAxiosPost.mockReset();
    mockAxiosPost.mockResolvedValue({ data: {} });
    useEditCellStore.setState({ editCell: null });
  });

  it("keeps top-level col, dataType, and originType alongside colDef.context", () => {
    const colDef = makeColDef({
      id: "col-json",
      name: "Payload",
      data_type: "json",
      origin_type: "evaluation",
      is_frozen: false,
      is_visible: true,
    });

    expect(colDef.dataType).toBe("json");
    expect(colDef.originType).toBe("evaluation");
    expect(colDef.col).toBe(colDef.context.col);
    expect(colDef.context.dataType).toBe("json");
    expect(colDef.context.originType).toBe("evaluation");
    expect(colDef.col.id).toBe("col-json");
    expect(colDef.col.dataType).toBe("json");
    expect(colDef.col.originType).toBe("evaluation");
  });

  it("renders typed cells and running skeletons in CustomCellRender without undefined or throw", () => {
    const jsonColDef = makeColDef({
      id: "col-json",
      name: "Payload",
      data_type: "json",
      origin_type: "dataset",
    });

    render(
      <CustomCellRender
        colDef={jsonColDef}
        column={{ colDef: jsonColDef, colId: "col-json" }}
        value='{"ok":true}'
        data={{ row_id: "row-1", "col-json": { cell_value: '{"ok":true}' } }}
      />,
    );

    const jsonCell = screen.getByTestId("json-cell-renderer");
    expect(jsonCell.getAttribute("data-origin-type")).toBe("dataset");

    const runningEvalColDef = makeColDef({
      id: "col-eval",
      name: "Score",
      data_type: "float",
      origin_type: "evaluation",
    });

    render(
      <CustomCellRender
        colDef={runningEvalColDef}
        column={{ colDef: runningEvalColDef, colId: "col-eval" }}
        value={null}
        data={{
          row_id: "row-2",
          "col-eval": { status: "running", cell_value: null },
        }}
      />,
    );

    const runningCell = screen.getByTestId("running-skeleton-renderer");
    expect(runningCell.getAttribute("data-origin-type")).toBe("evaluation");
  });

  it("reads dataType cleanly in DoubleClickEditCell and onCellValueChangedWrapper", async () => {
    const imageColDef = makeColDef({
      id: "col-img",
      name: "Screenshot",
      data_type: "image",
      origin_type: "dataset",
    });

    useEditCellStore.setState({
      editCell: {
        colDef: imageColDef,
        column: { colDef: imageColDef, colId: "col-img" },
        value: "https://example.com/a.png",
        data: { row_id: "row-1" },
      },
    });

    const queryClient = new QueryClient();
    render(
      <QueryClientProvider client={queryClient}>
        <DoubleClickEditCell dataset={{ id: "ds-1" }} />
      </QueryClientProvider>,
    );

    expect(screen.getByText("Edit Image")).toBeTruthy();
    expect(screen.getByTestId("edit-image-zoom").getAttribute("data-type")).toBe(
      "image",
    );

    const docColDef = makeColDef({
      id: "col-doc",
      name: "Spec",
      data_type: "document",
      origin_type: "dataset",
    });
    const refreshServerSide = vi.fn();
    const handler = onCellValueChangedWrapper(queryClient, { id: "ds-1" });
    handler({
      type: "cellValueChanged",
      source: "edit",
      column: { colId: "col-doc", colDef: docColDef },
      data: { row_id: "row-1" },
      newValue: "https://example.com/spec.pdf",
      oldValue: "",
      api: {
        getRowNode: () => ({ setDataValue: vi.fn() }),
        refreshServerSide,
      },
    });

    await waitFor(() => {
      expect(mockAxiosPost).toHaveBeenCalledTimes(1);
      expect(refreshServerSide).toHaveBeenCalledWith({});
    });
  });

  it("populates DevelopFilterBox buildProperties from getColumnConfig colDefs", () => {
    const colDefs = [
      makeColDef({
        id: "col-text",
        name: "Language",
        data_type: "text",
        origin_type: "dataset",
      }),
      makeColDef({
        id: "col-eval",
        name: "Relevance",
        data_type: "float",
        origin_type: "evaluation",
      }),
    ];

    const properties = buildProperties(colDefs);
    expect(properties).toHaveLength(2);
    expect(properties[0]).toMatchObject({
      id: "col-text",
      registryId: "dataset_column:col-text",
      name: "Language",
      type: "string",
      category: "dataset",
      originType: "dataset",
    });
    expect(properties[1]).toMatchObject({
      id: "col-eval",
      registryId: "dataset_column:col-eval",
      name: "Relevance",
      type: "number",
      category: "evaluation",
      originType: "evaluation",
    });
  });
});
