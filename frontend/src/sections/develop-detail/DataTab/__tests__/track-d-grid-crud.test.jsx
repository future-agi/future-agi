/* eslint-disable react/prop-types */
import React, { createRef, useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";
import axios from "src/utils/axios";
import AddColumnHeader from "../DataGrid/AddColumnHeader";
import EmptyColumnHeader from "../DataGrid/EmptyColumnHeader";
import { clampPopupToViewport } from "../DataGrid/postProcessDatasetPopup";
import CustomDevelopDetailColumn from "src/sections/common/CustomDevelopDetailColumn";
import TextArrayJsonCellRenderer from "src/sections/common/DevelopCellRenderer/CellRenderers/TextArrayJsonCellRenderer";
import CustomCheckboxEditor from "../CustomCellEditor/CustomCheckboxEditor";
import JsonCellEditor from "../DoubleClickEditCell/JsonCellEditor";
import FieldEditor from "../DatapointDrawerV2/FieldEditor";
import { validateEdit, validateYamlEdit } from "../DatapointDrawerV2/editValue";
import RowMoreMenu from "../DatapointDrawerV2/RowMoreMenu";
import CommentCard from "src/sections/common/Collab/CommentCard";
import useRowKeyboardNav from "src/sections/common/RowPanel/useRowKeyboardNav";
import { isPendingRowId } from "../Versions/pendingRows";
import {
  existingDatasetValidationSchema,
  SKIP_FIELD,
} from "src/sections/develop/AddRowDrawer/validation";
import { columnTypeProblem } from "src/sections/develop/AddRowDrawer/pasteMapping";
import BlankGridColumns from "src/sections/develop/AddDatasetDrawer/BlankGridColumns";
import ManuallyCreateDataset from "src/sections/develop/AddDatasetDrawer/ManuallyCreateDataset";
import AddColumnDrawer from "../../AddColumn/AddColumnDrawer";
import useDataGridLayout from "../DataGrid/useDataGridLayout";
import { useAddColumnDrawerStore, useProcessingStore } from "../../states";

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));
vi.mock("src/components/svg-color", () => ({
  default: (props) => <span data-testid="svg-color" {...props} />,
}));
vi.mock("@monaco-editor/react", () => ({
  Editor: ({ value, onChange, options }) => (
    <textarea
      aria-label="Monaco editor"
      value={value}
      disabled={options?.readOnly}
      onChange={(e) => onChange(e.target.value)}
    />
  ),
}));
vi.mock("src/sections/common/RowPanel/ShortcutSheet", () => ({
  KeyCap: ({ children }) => <kbd>{children}</kbd>,
}));
vi.mock("src/sections/develop/realBackendCaps", () => ({
  gridWritesClassic: () => true,
}));
vi.mock("src/pages/dashboard/Develop/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ setActionSource: vi.fn() }),
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("../../AddColumn/Expression/ExpressionColumnDialog", () => ({
  default: () => null,
}));

afterEach(() => {
  cleanup();
  act(() => {
    useAddColumnDrawerStore.setState({ openAddColumnDrawer: false });
    useProcessingStore.setState({ isProcessingData: false });
  });
});

describe("Track D — Grid headers & Add Column", () => {
  it("AddColumnHeader opens AddColumnDrawer on click", () => {
    render(<AddColumnHeader datasetId="ds-1" />);
    fireEvent.click(screen.getByTestId("grid-add-column"));
    expect(useAddColumnDrawerStore.getState().openAddColumnDrawer).toBe(true);
  });

  it("AddColumnHeader stays disabled and does not open drawer when read-only", () => {
    render(<AddColumnHeader datasetId="ds-1" disabled />);
    const btn = screen.getByTestId("grid-add-column");
    expect(btn).toBeDisabled();
    fireEvent.click(btn);
    expect(useAddColumnDrawerStore.getState().openAddColumnDrawer).toBe(false);
  });

  it("AddColumnHeader blocks drawer open when canAdd returns false", () => {
    render(<AddColumnHeader datasetId="ds-1" canAdd={() => false} />);
    fireEvent.click(screen.getByTestId("grid-add-column"));
    expect(useAddColumnDrawerStore.getState().openAddColumnDrawer).toBe(false);
  });

  it("AddColumnDrawer blocks submission when disabled or processing flips on while open", () => {
    const postSpy = vi
      .spyOn(axios, "post")
      .mockResolvedValue({ data: { result: { column_id: "c-new" } } });
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    act(() => useAddColumnDrawerStore.setState({ openAddColumnDrawer: true }));
    const { rerender } = render(
      <QueryClientProvider client={qc}>
        <AddColumnDrawer disabled={false} />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Text" }));
    const nameInput = screen.getByRole("textbox", { name: /Column name/i });
    fireEvent.change(nameInput, { target: { value: "summary" } });
    expect(screen.getByRole("button", { name: "Add Column" })).toBeEnabled();

    // Disabled prop flips true (e.g. synthetic generation 40% / as-of / viewer)
    rerender(
      <QueryClientProvider client={qc}>
        <AddColumnDrawer disabled />
      </QueryClientProvider>,
    );
    const submitBtn = screen.getByRole("button", { name: "Add Column" });
    expect(submitBtn).toBeDisabled();
    fireEvent.submit(submitBtn.closest("form"));
    expect(postSpy).not.toHaveBeenCalled();

    // Processing store flips true while prop is false
    rerender(
      <QueryClientProvider client={qc}>
        <AddColumnDrawer disabled={false} />
      </QueryClientProvider>,
    );
    act(() => useProcessingStore.setState({ isProcessingData: true }));
    const submitBtnWhileProcessing = screen.getByRole("button", {
      name: "Add Column",
    });
    expect(submitBtnWhileProcessing).toBeDisabled();
    fireEvent.submit(submitBtnWhileProcessing.closest("form"));
    expect(postSpy).not.toHaveBeenCalled();
    postSpy.mockRestore();
  });

  it("EmptyColumnHeader exposes column menu without expanding", () => {
    const onExpand = vi.fn();
    const showColumnMenu = vi.fn();
    render(
      <EmptyColumnHeader
        displayName="notes"
        col={{ stats: { empty_count: 9, total: 10 } }}
        eGridHeader={{ style: {} }}
        onExpand={onExpand}
        showColumnMenu={showColumnMenu}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "notes column menu" }));
    expect(showColumnMenu).toHaveBeenCalledTimes(1);
    expect(onExpand).not.toHaveBeenCalled();

    fireEvent.click(screen.getByText("notes"));
    expect(onExpand).toHaveBeenCalledTimes(1);
  });

  it("CustomDevelopDetailColumn sorts on click, renders sort icon, and stops menu propagation", () => {
    const progressSort = vi.fn();
    const showColumnMenu = vi.fn();
    const column = {
      getSort: () => "asc",
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    };
    render(
      <CustomDevelopDetailColumn
        versioned
        displayName="score"
        col={{ id: "c1", originType: "OTHERS", dataType: "integer", role: "input" }}
        eGridHeader={{ style: {} }}
        column={column}
        enableSorting
        progressSort={progressSort}
        showColumnMenu={showColumnMenu}
      />,
    );
    expect(screen.getByTestId("column-sort-asc")).toBeInTheDocument();

    // E2E contract: the column menu IconButton must remain the FIRST button in the header.
    const firstButton = screen.getAllByRole("button")[0];
    expect(firstButton).toBe(
      screen.getByRole("button", { name: "score column menu" }),
    );
    fireEvent.click(firstButton);
    expect(showColumnMenu).toHaveBeenCalledTimes(1);
    expect(progressSort).not.toHaveBeenCalled();

    fireEvent.click(screen.getByText("score"));
    expect(progressSort).toHaveBeenCalledWith(false);

    fireEvent.click(screen.getByText("score"), { shiftKey: true });
    expect(progressSort).toHaveBeenCalledWith(true);
  });
});

describe("Track D — Cell editors, renderers & viewport clamping", () => {
  it("JsonCellEditor preserves empty cell on untouched blur", () => {
    const ref = createRef();
    render(
      <JsonCellEditor
        ref={ref}
        value=""
        api={{ stopEditing: vi.fn() }}
        colDef={{}}
      />,
    );
    expect(ref.current.getValue()).toBe("");
  });

  it("clampPopupToViewport pulls off-screen right/bottom popups inside viewport", () => {
    const origW = window.innerWidth;
    const origH = window.innerHeight;
    Object.defineProperty(window, "innerWidth", { value: 1280, configurable: true });
    Object.defineProperty(window, "innerHeight", { value: 720, configurable: true });
    const popup = document.createElement("div");
    popup.style.left = "777px";
    popup.style.top = "400px";
    popup.getBoundingClientRect = () => ({
      left: 777,
      right: 1360,
      top: 400,
      bottom: 760,
      width: 583,
      height: 360,
    });
    clampPopupToViewport(popup);
    expect(Number.parseFloat(popup.style.left)).toBeLessThanOrEqual(1280 - 583 - 16);
    expect(Number.parseFloat(popup.style.top)).toBeLessThanOrEqual(720 - 360 - 16);
    Object.defineProperty(window, "innerWidth", { value: origW, configurable: true });
    Object.defineProperty(window, "innerHeight", { value: origH, configurable: true });
  });

  it("TextArrayJsonCellRenderer renders boolean false and number 0", () => {
    const { rerender } = render(
      <TextArrayJsonCellRenderer
        value={false}
        originType="OTHERS"
        formattedValueReason={() => ""}
      />,
    );
    expect(screen.getByText("false")).toBeInTheDocument();

    rerender(
      <TextArrayJsonCellRenderer
        value={0}
        originType="OTHERS"
        formattedValueReason={() => ""}
      />,
    );
    expect(screen.getByText("0")).toBeInTheDocument();
  });

  it("CustomCheckboxEditor closes only on Escape and accepts case-insensitive true", () => {
    const stopEditing = vi.fn();
    render(
      <CustomCheckboxEditor
        value="TRUE"
        onValueChange={vi.fn()}
        stopEditing={stopEditing}
      />,
    );
    expect(screen.getByRole("checkbox")).toBeChecked();
    fireEvent.keyDown(window, { key: "a" });
    expect(stopEditing).not.toHaveBeenCalled();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(stopEditing).toHaveBeenCalledTimes(1);
  });
});

describe("Track D — Row drawer editors, permissions & keyboard nav", () => {
  it("validates arrays, booleans, and whitespace floats in editValue", () => {
    expect(validateEdit('{"a":1}', "array").ok).toBe(false);
    expect(validateEdit("[1, 2]", "array")).toEqual({ ok: true, value: "[1,2]" });
    expect(validateYamlEdit("a: 1", "array").ok).toBe(false);
    expect(validateYamlEdit("- 1\n- 2", "array")).toMatchObject({
      ok: true,
      value: "[1,2]",
    });
    expect(validateEdit("", "boolean")).toEqual({ ok: true, value: "" });
    expect(validateEdit("TRUE", "boolean")).toEqual({ ok: true, value: "true" });
    expect(validateEdit("   ", "float")).toEqual({ ok: true, value: "" });
  });

  it("FieldEditor keeps empty JSON empty on YAML toggle and disables Cancel while saving", async () => {
    let finish;
    const onApply = vi.fn(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    render(
      <FieldEditor
        dataType="json"
        value=""
        onApply={onApply}
        onCancel={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "YAML" }));
    expect(screen.getByLabelText("Monaco editor").value).toBe("");

    fireEvent.click(screen.getByRole("button", { name: /Apply/ }));
    expect(screen.getByRole("button", { name: /Cancel/ })).toBeDisabled();
    await act(async () => finish());
  });

  it("useRowKeyboardNav blocks Cmd+Enter submit while a modal or AG Grid popup is open", () => {
    const submit = vi.fn();
    renderHook(() => useRowKeyboardNav({ enabled: true, keys: { submit } }));

    const modal = document.createElement("div");
    modal.className = "MuiModal-root";
    document.body.appendChild(modal);
    fireEvent.keyDown(document.body, { key: "Enter", metaKey: true, bubbles: true });
    expect(submit).not.toHaveBeenCalled();
    modal.remove();

    const popup = document.createElement("div");
    popup.className = "ag-popup-child";
    document.body.appendChild(popup);
    fireEvent.keyDown(document.body, { key: "Enter", metaKey: true, bubbles: true });
    expect(submit).not.toHaveBeenCalled();
    popup.remove();

    fireEvent.keyDown(document.body, { key: "Enter", metaKey: true, bubbles: true });
    expect(submit).toHaveBeenCalledTimes(1);
  });

  it("RowMoreMenu disables Add to annotation queue and hides divider for viewers", () => {
    render(
      <RowMoreMenu
        canEdit={false}
        items={{
          addToQueue: { onClick: vi.fn() },
          delete: { onClick: vi.fn() },
        }}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    const queueItem = screen.getByRole("menuitem", {
      name: /Add to annotation queue/i,
    });
    expect(queueItem).toHaveAttribute("aria-disabled", "true");
    expect(screen.queryByRole("separator")).not.toBeInTheDocument();
  });

  it("CommentCard hides reply/resolve/edit/delete and disables reactions when readOnly", () => {
    render(
      <CommentCard
        root
        readOnly
        comment={{
          id: "c1",
          body: "Historical note",
          author: { id: "u1", name: "Alice" },
          created_at: "2026-01-01T00:00:00Z",
          reactions: { "👍": ["u1"] },
        }}
        thread={{ root: { id: "c1" }, replies: [], can_resolve: true }}
        data={{
          me: { id: "u1", is_admin: true, perms: { view: true, edit: true } },
          limits: { reactions: ["👍"] },
        }}
        mutations={{ patch: vi.fn(), remove: vi.fn() }}
        onReply={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("comment-reply")).not.toBeInTheDocument();
    expect(screen.queryByTestId("comment-resolve")).not.toBeInTheDocument();
    expect(screen.queryByTestId("comment-edit-open")).not.toBeInTheDocument();
    expect(screen.queryByTestId("comment-delete")).not.toBeInTheDocument();
    expect(screen.getByTestId("comment-reaction")).toBeDisabled();
  });

  it("CommentCard exits edit mode and prevents saving when switched to readOnly=true", () => {
    const patch = vi.fn(() => Promise.resolve(true));
    const props = {
      root: true,
      comment: {
        id: "c1",
        body: "Original note",
        author: { id: "u1", name: "Alice" },
        created_at: "2026-01-01T00:00:00Z",
        reactions: {},
      },
      thread: { root: { id: "c1" }, replies: [], can_resolve: true },
      data: {
        me: { id: "u1", is_admin: true, perms: { view: true, edit: true } },
        limits: { reactions: ["👍"], body_max: 500 },
      },
      mutations: { patch, remove: vi.fn() },
      onReply: vi.fn(),
    };
    const { rerender } = render(<CommentCard {...props} readOnly={false} />);
    fireEvent.click(screen.getByTestId("comment-edit-open"));
    expect(screen.getByTestId("comment-edit")).toBeInTheDocument();

    rerender(<CommentCard {...props} readOnly />);
    expect(screen.queryByTestId("comment-edit")).not.toBeInTheDocument();
    expect(screen.queryByTestId("comment-edit-open")).not.toBeInTheDocument();
    expect(patch).not.toHaveBeenCalled();
  });
});

describe("Track D — Pending rows, Paste typing, Blank Grid & Column Ordering", () => {
  it("recognizes file- prefix in isPendingRowId", () => {
    expect(isPendingRowId("new-1")).toBe(true);
    expect(isPendingRowId("imp-2")).toBe(true);
    expect(isPendingRowId("file-3")).toBe(true);
    expect(isPendingRowId("00000000-0000-0000-0000-000000000001")).toBe(false);
  });

  it("rejects Copy-from-Dataset mapping when every checked column is skipped", () => {
    const schema = existingDatasetValidationSchema("ds-1", { a: true, b: true });
    const parsed = schema.safeParse({
      name: "",
      value: "src-1",
      dataType: "importData",
      config: { mapping: { a: SKIP_FIELD, b: SKIP_FIELD } },
    });
    expect(parsed.success).toBe(false);
  });

  it("columnTypeProblem rejects invalid typed paste values and allows valid/blank ones", () => {
    const cols = [
      { id: "c_int", name: "count", data_type: "integer" },
      { id: "c_bool", name: "flag", data_type: "boolean" },
    ];
    expect(columnTypeProblem([{ cells: { c_int: "abc" } }], cols)).toMatch(
      /whole number/i,
    );
    expect(columnTypeProblem([{ cells: { c_bool: "maybe" } }], cols)).toMatch(
      /true or false/i,
    );
    expect(
      columnTypeProblem([{ cells: { c_int: "42", c_bool: "true" } }], cols),
    ).toBeNull();
    expect(
      columnTypeProblem([{ cells: { c_int: "", c_bool: "" } }], cols),
    ).toBeNull();
  });

  it("BlankGridColumns offers Document, Image, and Audio column types", () => {
    function Wrapper() {
      const [columns, setColumns] = useState([{ name: "doc", role: "input" }]);
      return (
        <BlankGridColumns
          columns={columns}
          setColumns={setColumns}
          roles={[{ value: "input", label: "Input" }]}
        />
      );
    }
    render(<Wrapper />);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Column 1 type" }));
    expect(screen.getByRole("option", { name: "Document" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Image" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Audio" })).toBeInTheDocument();
  });

  it("BlankGridColumns flags column names exceeding 255 characters", () => {
    function Wrapper() {
      const [columns, setColumns] = useState([
        { name: "x".repeat(256), role: "input" },
      ]);
      return (
        <BlankGridColumns
          columns={columns}
          setColumns={setColumns}
          roles={[{ value: "input", label: "Input" }]}
        />
      );
    }
    render(<Wrapper />);
    expect(screen.getByText(/under 255 characters/i)).toBeInTheDocument();
  });

  it("ManuallyCreateDataset cleans up half-created empty dataset when media addColumn fails", async () => {
    const postSpy = vi
      .spyOn(axios, "post")
      .mockResolvedValueOnce({ data: { result: { dataset_id: "ds-half" } } })
      .mockRejectedValueOnce(new Error("Column creation failed"));
    const deleteSpy = vi
      .spyOn(axios, "delete")
      .mockResolvedValueOnce({ data: { status: true } });
    const getSpy = vi
      .spyOn(axios, "get")
      .mockResolvedValue({ data: { result: [] } });

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <ManuallyCreateDataset
          open
          onClose={vi.fn()}
          initialName="Media DS"
        />
      </QueryClientProvider>,
    );

    // Switch column 1 type to Document to exercise the empty+addColumn path.
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Column 1 type" }));
    fireEvent.click(screen.getByRole("option", { name: "Document" }));
    fireEvent.click(screen.getByRole("button", { name: "Create dataset" }));

    await waitFor(() => {
      expect(deleteSpy).toHaveBeenCalledWith(
        expect.any(String),
        expect.objectContaining({ data: { dataset_ids: ["ds-half"] } }),
      );
    });
    postSpy.mockRestore();
    deleteSpy.mockRestore();
    getSpy.mockRestore();
  });

  it("useDataGridLayout places newly added columns before system:source immediately", () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(["dataset-detail-average", "ds-new-col"], {
      data: {
        result: {
          column_config: [
            { id: "col-1", name: "input", origin_type: "OTHERS", role: "input" },
            { id: "col-2", name: "added_col", origin_type: "OTHERS", role: "metadata" },
          ],
        },
      },
    });
    const wrapper = ({ children }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => useDataGridLayout("ds-new-col", { commands: false, enabled: true }),
      { wrapper },
    );
    const ids = result.current.columns.map((c) => c.id);
    expect(ids.indexOf("col-2")).toBeGreaterThan(-1);
    expect(ids.indexOf("col-2")).toBeLessThan(ids.indexOf("system:source"));
  });
});
