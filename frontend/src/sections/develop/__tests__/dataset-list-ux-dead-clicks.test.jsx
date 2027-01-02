// @vitest-environment jsdom
/* eslint-disable react/prop-types */
// Track C regression suite: eliminates dead clicks, invisible click traps,
// dead layout voids, modality mislabeling, and mismatched controls on
// `/dashboard/develop`.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import DataTable from "src/components/data-table/DataTable";
import { headerMenuItems } from "src/sections/common/ux/oneview/headerMenuItems";
import {
  LOCK_TIP,
  frozenShare,
} from "src/sections/common/ux/oneview/ColumnsMenu";
import {
  canMoveColumnBy,
  isDefaultLayout,
  lockTipOf,
  resolveColumns,
} from "src/sections/common/ux/oneview/columnLayout";
import { NameCell, RowMenu } from "../DatasetListCells";
import DatasetCardList from "../DatasetCardList";
import { datasetListColumns } from "../datasetListColumns";
import { DATASET_LIST_COLUMNS } from "../datasetList";
import { DATASET_FIELDS } from "../organize/datasetFields";
import { groupColumnOf, groupOfColumn } from "../organize/datasetListView";
import { tableGroups, withGroupCondition } from "../organize/groupFilter";
import RealMoveToFolderDialog from "../organize/RealMoveToFolderDialog";
import useDatasetColumnsLite, {
  cancelDatasetColumnsQueries,
  datasetColumnsKey,
  markDatasetsDeleting,
  unmarkDatasetsDeleting,
} from "../useDatasetColumnsLite";

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  delete: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: api.get,
      post: api.post,
      delete: api.delete,
    },
  };
});
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-1" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-1" }),
}));

let client;
const wrap = (ui) =>
  renderWithRouter(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
    { route: "/dashboard/develop" },
  );

beforeEach(() => {
  api.get.mockReset().mockResolvedValue({
    data: { result: { columns: [], folders: [] } },
  });
  api.post.mockReset().mockResolvedValue({
    data: { result: { id: "new-folder-id", path: "evals/pdf" } },
  });
  api.delete.mockReset().mockResolvedValue({ data: { result: {} } });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  client.setQueryData(["capabilities"], {
    data: { features: { dataset_stars: { allowed: true } } },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
});

describe("Row click reliability & dead-click elimination", () => {
  it("NameCell opens directly via onOpen on plain left-click and preserves modifier clicks", () => {
    const onOpen = vi.fn();
    const onRowClick = vi.fn();
    const row = { id: "ds-1", name: "Image data set" };
    wrap(
      <div role="presentation" onClick={onRowClick}>
        <NameCell row={row} query="" onOpen={onOpen} />
      </div>,
    );
    const link = screen.getByRole("link", { name: "Image data set" });
    fireEvent.click(link);
    expect(onOpen).toHaveBeenCalledTimes(1);
    expect(onOpen).toHaveBeenCalledWith(row);
    // Direct navigation stops propagation so DataGrid onRowClick does not fire twice.
    expect(onRowClick).not.toHaveBeenCalled();

    onOpen.mockClear();
    fireEvent.click(link, { metaKey: true });
    expect(onOpen).not.toHaveBeenCalled();
    expect(onRowClick).not.toHaveBeenCalled();
  });

  it("RowMenu full-cell wrapper opens menu even when clicking padding around ⋮ and never bubbles to row", () => {
    const onRowClick = vi.fn();
    const row = { id: "ds-1", name: "Support QA" };
    wrap(
      <div role="presentation" onClick={onRowClick}>
        <RowMenu
          row={row}
          actions={{ open: vi.fn(), copyId: vi.fn() }}
          canEdit
          canDelete
        />
      </div>,
    );
    const btn = screen.getByRole("button", { name: "Support QA actions" });
    // Click the full-cell wrapper (parent around the tooltip/button), simulating cell padding.
    fireEvent.click(btn.parentElement);
    expect(onRowClick).not.toHaveBeenCalled();
    expect(screen.getByRole("menuitem", { name: "Copy dataset id" })).toBeVisible();
    // Clicking the menu backdrop closes the menu without bubbling back into openMenu.
    fireEvent.click(document.querySelector(".MuiBackdrop-root"));
    expect(screen.queryByRole("menuitem", { name: "Copy dataset id" })).toBeNull();
  });

  it("datasetListColumns hides drag handle when draggable=false and hides star when starsAvailable=false", () => {
    const cols = datasetListColumns({
      query: "",
      rowActions: { open: vi.fn() },
      canEdit: true,
      canDelete: true,
      draggable: false,
      starsAvailable: false,
      real: true,
    });
    const nameCol = cols.find((c) => c.id === "name");
    wrap(nameCol.cell({ row: { original: { id: "d1", name: "Plain" } } }));
    expect(screen.queryByRole("button", { name: /Drag Plain/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Star Plain" })).toBeNull();
  });

  it("datasetListColumns renders star before NameCell (adjacent to name) with direct clickability", () => {
    const cols = datasetListColumns({
      query: "",
      rowActions: { open: vi.fn() },
      canEdit: true,
      canDelete: true,
      draggable: false,
      starsAvailable: true,
      real: true,
    });
    const nameCol = cols.find((c) => c.id === "name");
    wrap(
      nameCol.cell({
        row: { original: { id: "d1", name: "Golden", starred: false } },
      }),
    );
    const starBtn = screen.getByRole("button", { name: "Star Golden" });
    const link = screen.getByRole("link", { name: "Golden" });
    expect(
      Boolean(
        starBtn.compareDocumentPosition(link) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
    expect(starBtn).toBeVisible();
  });

  it("DatasetCardList opens the card when tapping the static Created label while tapping <time> keeps tooltip-only behavior", () => {
    const onOpen = vi.fn();
    const row = {
      id: "d1",
      name: "Mobile QA",
      numberOfDatapoints: 3,
      createdAt: "2026-12-20T10:00:00Z",
    };
    wrap(
      <DatasetCardList
        items={[row]}
        selectedIds={[]}
        onToggle={vi.fn()}
        onOpen={onOpen}
        onContextMenu={vi.fn()}
        rowActions={{ open: onOpen }}
        canEdit
        canDelete
      />,
    );
    fireEvent.click(screen.getByText("Created"));
    expect(onOpen).toHaveBeenCalledTimes(1);

    onOpen.mockClear();
    fireEvent.click(screen.getByTestId("dataset-card-created"));
    expect(onOpen).not.toHaveBeenCalled();
  });
});

describe("DataTable fitContent, group header toggle & full-cell targets", () => {
  const COLUMNS = [
    { id: "name", accessorKey: "name", header: "Name", meta: { flex: 2 } },
    { id: "actions", header: "", size: 48, enableSorting: false },
  ];

  it("fitContent sizes short lists cleanly to content height capped at 100%", () => {
    const { container } = render(
      <DataTable
        ariaLabel="Datasets"
        columns={COLUMNS}
        data={[
          { id: "1", name: "One" },
          { id: "2", name: "Two" },
        ]}
        rowCount={2}
        rowHeight={44}
        headerHeight={28}
        fitContent
      />,
    );
    const root = container.firstElementChild;
    // 28 header + 2 * 44 rows + 2 border = 118px
    expect(getComputedStyle(root).height).toBe("118px");
    expect(getComputedStyle(root).maxHeight).toBe("100%");
  });

  it("clicking anywhere on a group header row toggles group collapse while Show all stops propagation", () => {
    const onRowClick = vi.fn();
    const onToggleGroup = vi.fn();
    const onShowAll = vi.fn();
    render(
      <DataTable
        ariaLabel="Datasets"
        columns={COLUMNS}
        data={[{ id: "1", name: "Alpha" }]}
        rowCount={5}
        onRowClick={onRowClick}
        onToggleGroup={onToggleGroup}
        groups={[
          {
            key: "asha",
            label: "Asha Rao",
            count: 5,
            rows: [{ id: "1", name: "Alpha" }],
            onShowAll,
          },
        ]}
      />,
    );
    fireEvent.click(screen.getByText(/Asha Rao · 5 datasets/));
    expect(onToggleGroup).toHaveBeenCalledWith("asha");
    expect(onRowClick).not.toHaveBeenCalled();

    onToggleGroup.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "Show all 5" }));
    expect(onShowAll).toHaveBeenCalledTimes(1);
    expect(onToggleGroup).not.toHaveBeenCalled();
  });

  it("headerMenuItems hides dead Freeze actions when canFreeze=false and enables Group by Owner/Source", () => {
    const fakeLayout = {
      columns: resolveColumns(DATASET_LIST_COLUMNS, {}),
      isDefault: isDefaultLayout(DATASET_LIST_COLUMNS, {}),
      canMoveBy: (id, d) => canMoveColumnBy(DATASET_LIST_COLUMNS, {}, id, d),
      pin() {},
      pinThrough() {},
      moveBy() {},
      hide() {},
      reset() {},
      openMenu() {},
    };
    const noFreeze = headerMenuItems(fakeLayout, "owner", {
      canFreeze: false,
      onGroup: vi.fn(),
    });
    expect(noFreeze.some((i) => i.id === "freeze")).toBe(false);
    expect(noFreeze.some((i) => i.id === "freezeThrough")).toBe(false);
    expect(noFreeze.some((i) => i.label === "Group by Owner")).toBe(true);

    const sourceMenu = headerMenuItems(fakeLayout, "source", {
      canFreeze: true,
      onGroup: vi.fn(),
    });
    expect(sourceMenu.some((i) => i.id === "freeze")).toBe(true);
    expect(sourceMenu.some((i) => i.label === "Group by Source")).toBe(true);
    expect(groupColumnOf("owner")).toBe("owner");
    expect(groupOfColumn("owner")).toBe("owner");
    expect(groupColumnOf("source")).toBe("source");
    expect(groupOfColumn("source")).toBe("source");
  });

  it("ColumnsMenu uses context-aware lock tooltips and measures MUI DataGrid frozen share", () => {
    expect(lockTipOf({ id: "name", label: "Name" })).toBe(
      "Name is always shown",
    );
    expect(lockTipOf({ id: "row", label: "Row" })).toBe(LOCK_TIP);
    expect(lockTipOf({ id: "input", label: "Input" })).toBe(LOCK_TIP);

    const root = document.createElement("div");
    root.className = "MuiDataGrid-root";
    root.getBoundingClientRect = () => ({ width: 1000 });
    const row = document.createElement("div");
    row.className = "MuiDataGrid-row";
    const pinnedCell = document.createElement("div");
    pinnedCell.className = "MuiDataGrid-cell";
    pinnedCell.style.position = "sticky";
    pinnedCell.style.left = "0px";
    pinnedCell.getBoundingClientRect = () => ({ width: 600 });
    row.appendChild(pinnedCell);
    root.appendChild(row);
    document.body.appendChild(root);
    try {
      expect(frozenShare(document)).toBeCloseTo(0.6, 5);
    } finally {
      document.body.removeChild(root);
    }
  });
});

describe("RealMoveToFolderDialog inline folder creation", () => {
  it("creates a new folder inline and moves the dataset when 0 folders exist", async () => {
    const onClose = vi.fn();
    const onDone = vi.fn();
    wrap(
      <RealMoveToFolderDialog
        datasets={[{ id: "ds-1", name: "PDFs" }]}
        onClose={onClose}
        onDone={onDone}
      />,
    );
    const input = await screen.findByLabelText("New folder");
    fireEvent.change(input, { target: { value: "evals/pdf" } });
    const moveBtn = screen.getByRole("button", { name: "Move", exact: true });
    expect(moveBtn).toBeEnabled();
    fireEvent.click(moveBtn);

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(api.post).toHaveBeenNthCalledWith(1, "/model-hub/dataset-folders/", {
      path: "evals/pdf",
    });
    expect(api.post).toHaveBeenNthCalledWith(
      2,
      "/model-hub/dataset-folders/move-datasets/",
      { dataset_ids: ["ds-1"], folder_id: "new-folder-id" },
    );
  });

  it("refuses to move to null if folder creation returns no id", async () => {
    api.post.mockResolvedValueOnce({ data: { result: {} } });
    const onClose = vi.fn();
    wrap(
      <RealMoveToFolderDialog
        datasets={[{ id: "ds-1", name: "PDFs" }]}
        onClose={onClose}
      />,
    );
    fireEvent.change(await screen.findByLabelText("New folder"), {
      target: { value: "evals/bad" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Move", exact: true }));
    expect(
      await screen.findByText(/Couldn't create the folder/i),
    ).toBeVisible();
    expect(api.post).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
  });

  it("reuses created folder id on retry when move fails after folder creation", async () => {
    api.post
      .mockResolvedValueOnce({
        data: { result: { id: "created-1", path: "evals/retry" } },
      })
      .mockRejectedValueOnce(new Error("Temporary move failure"))
      .mockResolvedValueOnce({
        data: { result: { dataset_ids: ["ds-1"], folder_id: "created-1" } },
      });
    const onClose = vi.fn();
    wrap(
      <RealMoveToFolderDialog
        datasets={[{ id: "ds-1", name: "PDFs" }]}
        onClose={onClose}
      />,
    );
    fireEvent.change(await screen.findByLabelText("New folder"), {
      target: { value: "evals/retry" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Move", exact: true }));
    expect(await screen.findByText("Temporary move failure")).toBeVisible();
    expect(onClose).not.toHaveBeenCalled();

    // Retrying skips duplicate folder creation and moves directly to created-1.
    fireEvent.click(screen.getByRole("button", { name: "Move", exact: true }));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(api.post).toHaveBeenCalledTimes(3);
    expect(api.post).toHaveBeenNthCalledWith(
      3,
      "/model-hub/dataset-folders/move-datasets/",
      { dataset_ids: ["ds-1"], folder_id: "created-1" },
    );
  });
});

describe("Grouped Show all, Cmd/middle-click row open & deleted columns suppression", () => {
  it("withGroupCondition deduplicates field filters and tableGroups invokes onShowAll", () => {
    const field = { id: "owner", type: "categorical" };
    const existing = [
      {
        column_id: "owner",
        filter_config: {
          filter_type: "categorical",
          filter_op: "in",
          filter_value: ["Old"],
        },
      },
      {
        column_id: "tag",
        filter_config: {
          filter_type: "categorical",
          filter_op: "in",
          filter_value: ["qa"],
        },
      },
    ];
    const next = withGroupCondition(existing, field, { key: "Asha Rao" });
    expect(next).toHaveLength(2);
    expect(next.filter((c) => c.column_id === "owner")).toEqual([
      {
        column_id: "owner",
        filter_config: {
          filter_type: "categorical",
          filter_op: "in",
          filter_value: ["Asha Rao"],
        },
      },
    ]);

    const onShowAll = vi.fn();
    const groups = tableGroups(
      [{ key: "Asha Rao", label: "Asha Rao", count: 40, datasets: [{ id: "1" }] }],
      { field, filters: existing, onShowAll },
    );
    groups[0].onShowAll();
    expect(onShowAll).toHaveBeenCalledWith(
      next,
      expect.objectContaining({ key: "Asha Rao" }),
    );
  });

  it("withGroupCondition preserves distinct predicates on multivalued fields (tag=billing + Show all qa) and deduplicates exact matches", () => {
    const tagField = DATASET_FIELDS.find((f) => f.id === "tag");
    expect(tagField?.multi).toBe(true);
    const billing = {
      column_id: "tag",
      filter_config: {
        filter_type: "categorical",
        filter_op: "in",
        filter_value: ["billing"],
      },
    };
    const expanded = withGroupCondition([billing], tagField, { key: "qa" });
    expect(expanded).toEqual([
      billing,
      {
        column_id: "tag",
        filter_config: {
          filter_type: "categorical",
          filter_op: "in",
          filter_value: ["qa"],
        },
      },
    ]);
    // Repeated Show all on the same group does not duplicate the condition.
    expect(withGroupCondition(expanded, tagField, { key: "qa" })).toEqual(
      expanded,
    );
  });

  it("DataTable keeps actions cell padding: 0 even when pinnedRight='actions' under horizontal overflow", async () => {
    const proto = HTMLElement.prototype;
    const own = (k, v) =>
      Object.defineProperty(proto, k, {
        configurable: true,
        get() {
          return this.classList?.contains("MuiDataGrid-virtualScroller")
            ? v
            : 0;
        },
      });
    own("scrollWidth", 1200);
    own("clientWidth", 600);
    try {
      render(
        <DataTable
          ariaLabel="Datasets"
          columns={[
            { id: "name", accessorKey: "name", header: "Name", size: 800 },
            { id: "actions", header: "", size: 48, enableSorting: false },
          ]}
          data={[{ id: "ds-1", name: "Golden" }]}
          rowCount={1}
          pinnedRight="actions"
          showScrollbar
        />,
      );
      await screen.findByText("Golden");
      const cell = document.querySelector(
        '.MuiDataGrid-cell[data-field="actions"]',
      );
      await waitFor(() =>
        expect(getComputedStyle(cell).position).toBe("sticky"),
      );
      expect(getComputedStyle(cell).paddingLeft).toBe("0px");
      expect(getComputedStyle(cell).paddingRight).toBe("0px");
    } finally {
      delete proto.scrollWidth;
      delete proto.clientWidth;
    }
  });

  it("DataTable forwards mouse event on Cmd-click and makes middle-click opt-in via onRowAuxClick", () => {
    const onRowClick = vi.fn();
    const onRowAuxClick = vi.fn();
    const columns = [
      { id: "name", accessorKey: "name", header: "Name", meta: { flex: 1 } },
    ];
    const { rerender } = render(
      <DataTable
        ariaLabel="Datasets"
        columns={columns}
        data={[{ id: "ds-1", name: "Golden" }]}
        rowCount={1}
        onRowClick={onRowClick}
      />,
    );
    const cell = screen.getByText("Golden");
    fireEvent.click(cell, { metaKey: true });
    expect(onRowClick).toHaveBeenCalledWith(
      expect.objectContaining({ id: "ds-1" }),
      expect.objectContaining({ metaKey: true }),
    );

    // Without onRowAuxClick, middle-click never triggers onRowClick for shared callers.
    onRowClick.mockClear();
    const rowEl = document.querySelector('.MuiDataGrid-row[data-id="ds-1"]');
    fireEvent(
      rowEl,
      new MouseEvent("auxclick", { bubbles: true, cancelable: true, button: 1 }),
    );
    expect(onRowClick).not.toHaveBeenCalled();

    // With opt-in onRowAuxClick, middle-click delivers the row and event.
    rerender(
      <DataTable
        ariaLabel="Datasets"
        columns={columns}
        data={[{ id: "ds-1", name: "Golden" }]}
        rowCount={1}
        onRowClick={onRowClick}
        onRowAuxClick={onRowAuxClick}
      />,
    );
    fireEvent(
      document.querySelector('.MuiDataGrid-row[data-id="ds-1"]'),
      new MouseEvent("auxclick", { bubbles: true, cancelable: true, button: 1 }),
    );
    expect(onRowAuxClick).toHaveBeenCalledWith(
      expect.objectContaining({ id: "ds-1" }),
      expect.objectContaining({ button: 1 }),
    );
    expect(onRowClick).not.toHaveBeenCalled();
  });

  it("useDatasetColumnsLite suppresses fetches for deleting datasets and cancels cached queries", async () => {
    function Probe({ id }) {
      const q = useDatasetColumnsLite(id);
      return <span data-testid="probe">{q.fetchStatus}</span>;
    }
    markDatasetsDeleting(["del-1"]);
    wrap(<Probe id="del-1" />);
    expect(screen.getByTestId("probe")).toHaveTextContent("idle");
    expect(api.get).not.toHaveBeenCalled();

    client.setQueryData(datasetColumnsKey("del-2"), {
      data: { result: { columns: [{ name: "a", data_type: "text" }] } },
    });
    cancelDatasetColumnsQueries(client, ["del-2"]);
    expect(client.getQueryData(datasetColumnsKey("del-2"))).toBeUndefined();

    unmarkDatasetsDeleting(["del-1"]);
  });

  it("useDatasetColumnsLite respects QueryClient defaultOptions.queries.retry = false", async () => {
    function Probe({ id }) {
      const q = useDatasetColumnsLite(id);
      return <span data-testid="probe-status">{q.status}</span>;
    }
    api.get.mockRejectedValueOnce(new Error("Columns unavailable"));
    wrap(<Probe id="fail-no-retry" />);
    await waitFor(() =>
      expect(screen.getByTestId("probe-status")).toHaveTextContent("error"),
    );
    expect(api.get).toHaveBeenCalledTimes(1);
  });

  it("useDatasetColumnsLite skips retries on 400/403/404 even when QueryClient retries are enabled", async () => {
    const retryClient = new QueryClient({
      defaultOptions: { queries: { retry: 2, retryDelay: 0, gcTime: 0 } },
    });
    function Probe({ id }) {
      const q = useDatasetColumnsLite(id);
      return (
        <span data-testid={`probe-${id}`}>
          {q.isSuccess ? (q.data?.[0]?.name ?? "ok") : q.status}
        </span>
      );
    }
    try {
      for (const statusCode of [400, 403, 404]) {
        api.get.mockReset();
        api.get.mockRejectedValueOnce(
          Object.assign(new Error(`HTTP ${statusCode}`), { statusCode }),
        );
        const id = `skip-${statusCode}`;
        const { unmount } = renderWithRouter(
          <QueryClientProvider client={retryClient}>
            <Probe id={id} />
          </QueryClientProvider>,
          { route: "/dashboard/develop" },
        );
        // eslint-disable-next-line no-await-in-loop
        await waitFor(() =>
          expect(screen.getByTestId(`probe-${id}`)).toHaveTextContent("error"),
        );
        expect(api.get).toHaveBeenCalledTimes(1);
        unmount();
      }

      // Transient 5xx still retries according to QueryClient defaults.
      api.get.mockReset();
      api.get
        .mockRejectedValueOnce(
          Object.assign(new Error("Server error"), { statusCode: 500 }),
        )
        .mockResolvedValueOnce({
          data: { result: { columns: [{ id: "c1", name: "Prompt" }] } },
        });
      renderWithRouter(
        <QueryClientProvider client={retryClient}>
          <Probe id="retry-500" />
        </QueryClientProvider>,
        { route: "/dashboard/develop" },
      );
      await waitFor(() =>
        expect(screen.getByTestId("probe-retry-500")).toHaveTextContent(
          "Prompt",
        ),
      );
      expect(api.get).toHaveBeenCalledTimes(2);
    } finally {
      retryClient.clear();
    }
  });
});
