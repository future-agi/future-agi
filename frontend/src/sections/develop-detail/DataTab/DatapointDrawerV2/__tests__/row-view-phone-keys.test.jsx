// The row detail panel hides its keyboard-shortcut strip on phone widths
// (nothing to press on a touch screen); wider windows keep it.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { h, Null } = vi.hoisted(() => ({
  h: {
    nav: null,
    bodyProps: null,
    line2Props: null,
    keys: null,
    hasPending: false,
    setRowTab: vi.fn(),
    notify: vi.fn(),
  },
  Null: () => null,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner", user: {} }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  const pending = () => new Promise(() => {});
  return {
    ...real,
    default: { ...real.default, get: pending, post: pending },
  };
});
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: Null,
}));
vi.mock(
  "src/sections/annotations/queues/components/add-to-queue-dialog",
  () => ({ default: Null }),
);
// The shell renders its header's line 2 and its body (both stubs below).
vi.mock("src/sections/common/RowPanel/RowPanelShell", () => ({
  default: ({ header, children, footer }) => (
    <>
      {header?.line2}
      {children}
      {footer}
    </>
  ),
}));
vi.mock("src/sections/common/RowPanel/ShortcutSheet", () => ({
  default: Null,
}));
vi.mock("src/sections/common/EvaluationDrawer/getEvalsList", () => ({
  useEvalsList: () => ({ data: undefined }),
}));
vi.mock("src/api/develop/row-view", () => ({
  useDatasetSplitList: () => ({ data: undefined }),
  useRowRuns: () => ({ data: undefined }),
  rowViewKeys: { all: () => ["row-view"] },
}));
vi.mock("src/sections/common/ux/CopyId", () => ({ default: Null }));
vi.mock("src/sections/common/ux/CopyButton", () => ({
  copyText: async () => true,
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: h.notify }));
vi.mock("src/sections/common/ux/ConfirmDialog", () => ({ default: Null }));
vi.mock("src/sections/common/ux/oneview/Hint", () => ({
  default: ({ children }) => <div data-testid="keys-hint">{children}</div>,
  readDismissed: () => [],
  useHintStore: (select) => select({ dismissed: {} }),
}));
vi.mock("src/sections/common/ux/oneview/layoutPrefs", () => ({
  PROTO_USER_ID: "proto-user",
  useLayoutUserId: () => "u1",
}));
vi.mock("../../Versions/PendingChangesGate", () => ({
  useOpenSaveVersion: () => () => {},
}));
vi.mock("src/sections/common/Datasets/datasetKind", () => ({
  useDatasetKind: () => ({ kind: "rows", dataset: { name: "Seed" } }),
}));
vi.mock("src/sections/develop-detail/TaskSuite/itemModel", () => ({
  isExpiredSource: () => false,
  rowKindOf: () => "row",
}));
vi.mock("../../Versions/changeSetStore", () => ({
  METADATA_COLUMN: "__row_metadata__",
  ROW_STATUS_LABEL: {},
  useChangeSet: () => ({
    ops: [],
    byCell: {},
    deletedRowIds: [],
    pendingStatus: {},
    hasPending: h.hasPending,
    addOp: () => {},
    revert: () => {},
  }),
  useChangeSetStore: { getState: () => ({ getOps: () => [] }) },
}));
vi.mock("../../Versions/pendingRows", () => ({
  findAddRowOp: () => null,
  isBlankAddRow: () => h.nav.isPending,
  isImportedRowId: () => false,
}));
vi.mock("src/api/develop/dataset-versions", () => ({
  latestOf: () => null,
  useAsOfVersion: () => ({ latest: null }),
  useDatasetVersions: () => ({ data: undefined }),
}));
vi.mock("../../Versions/RestoreRowsDialog", () => ({
  default: Null,
  useRestoreRowsDialog: { getState: () => ({ open: () => {} }) },
}));
vi.mock("../../Versions/versionText", () => ({ restorableRows: () => null }));
vi.mock("../RowViewBody", () => ({
  default: (props) => {
    h.bodyProps = props;
    return null;
  },
}));
vi.mock("src/sections/common/Find/FindBar", () => ({ default: Null }));
vi.mock("../RowRawTab", () => ({ default: Null }));
vi.mock("../RowViewStates", () => ({
  RowBanner: Null,
  deletedRowText: () => "",
}));
vi.mock("../RowViewHeader", () => ({
  RowKeyStrip: () => <div data-testid="row-key-strip" />,
  RowPositionText: Null,
  RowHeaderActions: Null,
  RowHeaderLine2: (props) => {
    h.line2Props = props;
    return null;
  },
  RowHeaderMenu: Null,
}));
vi.mock("../ConversationTab", () => ({ default: Null }));
vi.mock("../SourceTrajectoryTab", () => ({ default: Null }));
vi.mock("../RowHeaderPills", () => ({ DraftRowChip: Null, UnsavedPill: Null }));
vi.mock("../useRowActions", () => ({
  default: () => ({
    copyLink: () => {},
    duplicate: () => {},
    remove: () => {},
    download: () => {},
    newExperiment: () => {},
    selectInGrid: () => {},
    copyRowJson: () => {},
  }),
}));
vi.mock("../rowAccessGate", () => ({
  rowViewGate: () => ({ canEdit: true, annotate: true, editReason: null }),
  activityBadge: () => 0,
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({
    can: { edit: true, download: true, run: true },
    reason: () => "",
  }),
}));
vi.mock("src/api/develop/row-collab", () => ({
  useRowComments: () => ({ data: undefined }),
}));
vi.mock("../useRowNavigation", () => ({ default: () => h.nav }));
vi.mock("../useRowViewShortcuts", () => ({
  default: (options) => {
    h.keys = options;
  },
}));
vi.mock("../useRowViewUrl", () => ({
  default: () => ({
    rowId: "R",
    rowTab: "row",
    full: false,
    editField: null,
    openRow: () => {},
    closeRow: () => {},
    setRowTab: h.setRowTab,
    setFull: () => {},
    clearEditField: () => {},
  }),
}));
vi.mock("src/sections/develop/realBackendCaps", () => ({
  gridWritesClassic: () => true,
}));
vi.mock("../../Versions/classicWrites", () => ({
  refusalSentence: () => "",
  writeCellClassic: () => Promise.resolve(),
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    refreshGrid: () => {},
    gridApi: { current: null },
  }),
}));

import RowView from "../RowView";

const navWith = (row, extra = {}) => ({
  row,
  view: null,
  loaded: Boolean(row),
  isPending: false,
  pendingGone: false,
  isLoading: !row,
  isError: false,
  refetch: () => {},
  position: null,
  outside: false,
  notFound: false,
  goPrev: () => {},
  goNext: () => {},
  prevDisabled: true,
  nextDisabled: false,
  nav: {},
  ...extra,
});

// A loaded row as dev's get-row-data answers it: row_id + cells, no order.
const LOADED_NO_ORDER = { row_id: "R", "col-1": { cell_value: "x" } };

const client = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});
const ui = () => (
  <QueryClientProvider client={client}>
    <HelmetProvider>
      <MemoryRouter initialEntries={["/dashboard/develop/ds-1?row=R"]}>
        <Routes>
          <Route path="/dashboard/develop/:dataset" element={<RowView />} />
        </Routes>
      </MemoryRouter>
    </HelmetProvider>
  </QueryClientProvider>
);

const phone = (on) => {
  window.matchMedia = (query) => ({
    matches: on && query.includes("max-width:599"),
    media: query,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  });
};

beforeEach(() => {
  h.nav = navWith({ row_id: "R", order: 1, "col-1": { cell_value: "x" } });
});
afterEach(() => {
  cleanup();
  h.nav = null;
  h.hasPending = false;
});

describe("Row view Cmd+S", () => {
  it("saves a version only while changes wait for one", () => {
    phone(false);
    render(ui());
    // Without this handler Cmd+S applies the open editor (useRowKeyboardNav).
    expect(h.keys.onSaveVersion).toBeUndefined();
    expect(h.keys.onSubmit).toBeTypeOf("function");
    cleanup();
    h.hasPending = true;
    render(ui());
    expect(h.keys.onSaveVersion).toBeTypeOf("function");
  });
});

// The server sends `role: null` for a column without a role
// (stored_column_role); earlier answers had no `role` at all.
describe("Row view Edit and E", () => {
  const column = (id, extra) => ({
    id,
    name: id,
    origin_type: "OTHERS",
    data_type: "text",
    ...extra,
  });
  const evaluation = column("judge", {
    origin_type: "evaluation",
    data_type: "boolean",
    role: null,
  });
  const show = (columns) => {
    phone(false);
    client.setQueryData(["dataset-detail-average", "ds-1"], {
      data: { result: { column_config: columns } },
    });
    render(ui());
  };
  const pressE = (columns) => {
    show(columns);
    h.notify.mockClear();
    act(() => h.keys.onEdit());
    return h.bodyProps.edit.editingId;
  };
  afterEach(() => client.clear());

  it.each([
    ["no role", [evaluation, column("a", { role: null }), column("b")], "a"],
    ["no role key", [column("a"), column("b")], "a"],
    ["only Metadata", [evaluation, column("m", { role: "metadata" })], "m"],
    [
      "Expected first",
      [
        column("a", { role: null }),
        column("i", { role: "input" }),
        column("e", { role: "expected" }),
      ],
      "e",
    ],
  ])("edits a field of a row with %s", (_label, columns, field) => {
    expect(pressE(columns)).toBe(field);
    expect(h.notify).not.toHaveBeenCalled();
  });

  it("says so when the row has no field to edit", () => {
    expect(pressE([evaluation])).toBeNull();
    expect(h.notify).toHaveBeenCalledWith(
      "This row has no field to edit.",
      expect.anything(),
    );
  });

  it.each([
    ["no role", [evaluation, column("a", { role: null }), column("b")], "a"],
    ["no role key", [column("a"), column("b")], "a"],
    ["only Metadata", [evaluation, column("m", { role: "metadata" })], "m"],
    [
      "Input first",
      [
        column("a", { role: null }),
        column("e", { role: "expected" }),
        column("i", { role: "input" }),
      ],
      "i",
    ],
  ])("starts a blank new row with %s in edit", (_label, columns, field) => {
    h.nav = navWith({ row_id: "R" }, { isPending: true });
    show(columns);
    expect(h.bodyProps.edit.editingId).toBe(field);
  });
});

describe("Row view tab keys", () => {
  it("1–4 switch the tab, but answer the label inside the label form", () => {
    phone(false);
    render(ui());
    const form = document.createElement("div");
    form.setAttribute("data-row-label-form", "");
    const star = form.appendChild(document.createElement("button"));
    h.setRowTab.mockClear();
    h.keys.onTab({ key: "2", target: star });
    expect(h.setRowTab).not.toHaveBeenCalled();
    h.keys.onTab({ key: "2", target: document.body });
    expect(h.setRowTab).toHaveBeenCalledTimes(1);
  });
});

describe("Row view key strip on phones", () => {
  it("shows the shortcut strip on a desktop width", () => {
    phone(false);
    render(ui());
    expect(screen.getByTestId("row-key-strip")).toBeTruthy();
  });

  it("hides the shortcut strip and its footer on a phone width", () => {
    phone(true);
    render(ui());
    expect(screen.queryByTestId("row-key-strip")).toBeNull();
    expect(screen.queryByTestId("keys-hint")).toBeNull();
  });
});
