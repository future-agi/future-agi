import React, { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AllCommunityModule, ModuleRegistry } from "ag-grid-community";
import { AllEnterpriseModule } from "ag-grid-enterprise";

const { state, Null, Pass, notify } = vi.hoisted(() => ({
  state: { api: null },
  Null: () => null,
  Pass: ({ children }) => children,
  notify: vi.fn(),
}));
vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    setGridApi: (api) => {
      state.api = api;
    },
    setRefetchTable: () => {},
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => undefined }));
vi.mock("../developDataGrid.css", () => ({}));
vi.mock("src/api/develop/develop-detail", async (original) => ({
  ...(await original()),
  useDevelopDatasetList: () => ({ data: [] }),
}));
vi.mock("src/api/develop/dataset-splits", async (original) => ({
  ...(await original()),
  useDatasetSplits: () => ({ data: { splits: [] } }),
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({ can: { view: true, edit: true, run: true } }),
}));
vi.mock("src/sections/common/EvaluationDrawer/getEvalsList", () => ({
  useEvalsList: () => ({ data: undefined }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify }));
vi.mock("../common", async (original) => ({
  ...(await original()),
  getColumnConfig: ({ eachCol }) => ({
    field: eachCol.id,
    colId: eachCol.id,
    headerName: eachCol.name,
  }),
}));
// Only the surrounding status text is omitted. The shipped footer links and
// view store select the filter consumed by the real production datasource.
vi.mock("../DataTabStatusBar", async () => {
  const { default: Footer } = await import(
    "src/sections/common/Collab/CollabFooterLinks"
  );
  const { useDataGridView } = await import("../DataGrid/useDataGridView");
  return {
    default: function FooterPanel({ datasetId }) {
      const view = useDataGridView(datasetId);
      return <Footer datasetId={datasetId} gridView={view} />;
    },
  };
});
vi.mock("../DataTabLayout", () => ({ default: Pass }));
// In particular, do not add an enabled table observer in the filter box.
vi.mock("../DevelopFilters/DevelopFilterBox", () => ({ default: Null }));
vi.mock("../DataGrid/SystemFilterPills", () => ({ default: Null }));
vi.mock("src/sections/common/Preview/SameOnEveryRowLine", () => ({
  default: Null,
}));
vi.mock("../Splits/ManageSplitsDialog", () => ({ default: Null }));
vi.mock("../TopBanner", () => ({ default: Null }));
vi.mock("../AddRowData", () => ({ default: Null }));
vi.mock("../EditColumnName", () => ({ default: Null }));
vi.mock("../EditColumnType", () => ({ default: Null }));
vi.mock("../DeleteColumn", () => ({ default: Null }));
vi.mock("../AddEvaluationFeeback/AddEvaluationFeeback", () => ({
  default: Null,
}));
vi.mock("../ImprovePrompt/ImprovePrompt", () => ({ default: Null }));
vi.mock("../DoubleClickEditCell/DoubleClickEditCell", () => ({
  default: Null,
}));
vi.mock("src/components/PdfPreviewDrawer", () => ({ default: Null }));
vi.mock(
  "src/sections/common/DevelopCellRenderer/EvaluateCellRenderer/CompositeEvalDialog",
  () => ({ default: Null }),
);
vi.mock(
  "src/components/custom-audio/context-provider/AudioPlaybackContext",
  () => ({ AudioPlaybackProvider: Pass }),
);
vi.mock("../../Common/SingleImageViewer/SingleImageViewerProvider", () => ({
  default: Pass,
}));
vi.mock("../../Common/MultiImageViewer", () => ({
  MultiImageViewerProvider: Pass,
}));
vi.mock(
  "src/sections/common/DevelopCellRenderer/CellRenderers/RunningSkeletonRenderer",
  () => ({ default: Null }),
);

import axios, { endpoints } from "src/utils/axios";
import {
  fetchAssignments,
  useAssignments,
  usePatchAssignment,
} from "src/api/develop/row-collab";
import { setCollabOfferForTest } from "src/sections/common/Collab/collabOffer";
import AssignDialog from "src/sections/common/Collab/AssignDialog";
import AssignmentPill from "src/sections/common/Collab/AssignmentPill";
import DevelopDataV2 from "../DevelopDataV2";
import {
  clearDataGridFilters,
  getDataGridView,
  useDataGridViewStore,
} from "../DataGrid/useDataGridView";

ModuleRegistry.registerModules([AllCommunityModule, AllEnterpriseModule]);

const DATASET = "10000000-0000-4000-8000-000000000001";
const FOREIGN = "10000000-0000-4000-8000-000000000002";
const ROWS = [
  "20000000-0000-4000-8000-000000000001",
  "20000000-0000-4000-8000-000000000002",
  "20000000-0000-4000-8000-000000000003",
];
const ME = "30000000-0000-4000-8000-000000000001";
const OTHER = "30000000-0000-4000-8000-000000000002";
const COLUMNS = [{ id: "col-a", name: "question", status: "Completed" }];
const person = (id) => ({ id, name: id === ME ? "Reviewer" : "Teammate" });
const ok = (result) => ({ data: { status: true, result } });
const filterFor = (who) => [
  {
    column_id: "system:assigned_to",
    filter_config: {
      filter_type: "categorical",
      filter_op: "in",
      filter_value: [who],
    },
  },
];
const recordFor = (row_id, assignee_id) => ({
  id: `40000000-0000-4000-8000-00000000000${ROWS.indexOf(row_id) + 1}`,
  dataset_id: DATASET,
  row_id,
  example_id: null,
  run_id: null,
  status: "open",
  assignee: person(assignee_id),
  assigned_by: person(ME),
  due_at: null,
  note: "",
});
let assignments;
let get;
let client;

// Drive shipped dialogs/pills beside the mounted grid. PATCH reassignment is
// also exercised via its public hook (the pill's Change assignee uses POST).
function AssignmentActions() {
  const summary = useAssignments(DATASET);
  const patch = usePatchAssignment(DATASET);
  const [creating, setCreating] = useState(false);
  return (
    <>
      <button onClick={() => setCreating(true)}>Assign third row</button>
      <button
        onClick={() =>
          patch.mutate({
            assignmentId: summary.data.assignments.find(
              (a) => a.row_id === ROWS[2],
            ).id,
            patch: { assignee_id: ME },
          })
        }
      >
        Reassign with PATCH
      </button>
      {creating && (
        <AssignDialog
          open
          datasetId={DATASET}
          rowIds={[ROWS[2]]}
          onClose={() => setCreating(false)}
        />
      )}
      {(summary.data?.assignments ?? []).map((assignment) => (
        <div
          key={assignment.id}
          data-testid={`assignment-${assignment.row_id}`}
        >
          <AssignmentPill
            datasetId={DATASET}
            assignment={assignment}
            meId={ME}
            canEdit
          />
        </div>
      ))}
    </>
  );
}

beforeEach(() => {
  // restoreAllMocks clears the global stub; the grid asks for the phone width.
  window.matchMedia = (query) => ({
    matches: false,
    media: query,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
  });
  state.api = null;
  notify.mockReset();
  setCollabOfferForTest({
    all: false,
    madeReal: ["dataset.collab.assignments"],
  });
  useDataGridViewStore.setState({ views: {} });
  clearDataGridFilters(DATASET);
  useDataGridViewStore.getState().patch(FOREIGN, { hydratedAt: 17 });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["dataset-detail", FOREIGN], ok({ table: [] }));
  assignments = [recordFor(ROWS[0], ME), recordFor(ROWS[1], OTHER)];
  get = vi.spyOn(axios, "get").mockImplementation(async (path, { params }) => {
    const opened = assignments.filter((a) => a.status === "open");
    if (path === endpoints.develop.w4.assignments(DATASET)) {
      const scoped = opened.filter(
        (a) => params.assignee !== "me" || a.assignee.id === ME,
      );
      return ok({
        assignments: scoped,
        row_ids: scoped.map((a) => a.row_id),
        counts: {
          open: scoped.length,
          overdue: 0,
          done: 0,
          unassigned: ROWS.length - opened.length,
        },
        open_rows: scoped.length,
        people: [ME, OTHER].map((id) => ({
          ...person(id),
          open: opened.filter((a) => a.assignee.id === id).length,
          rows: opened.filter((a) => a.assignee.id === id).length,
        })),
        members: [ME, OTHER].map((id) => ({
          ...person(id),
          email: `${id === ME ? "reviewer" : "teammate"}@example.test`,
          can_view: true,
        })),
        limits: { max_rows: 500 },
        me: { ...person(ME), perms: { view: true, edit: true } },
      });
    }
    expect(path).toBe(endpoints.develop.getDatasetDetail(DATASET));
    if (params.column_config_only) return ok({ column_config: COLUMNS });
    const filters = JSON.parse(params.filters);
    const who = filters[0]?.filter_config.filter_value[0];
    expect(filters).toEqual(who ? filterFor(who) : []);
    const rowIds = ROWS.filter((id) => {
      if (!who) return true;
      const a = opened.find((record) => record.row_id === id);
      if (who === "nobody") return !a;
      if (who === "anyone") return Boolean(a);
      return a?.assignee.id === (who === "me" ? ME : who);
    });
    return ok({
      column_config: COLUMNS,
      table: rowIds.map((row_id) => ({
        row_id,
        "col-a": { cell_value: row_id },
      })),
      metadata: { total_rows: rowIds.length },
    });
  });
  vi.spyOn(axios, "post").mockImplementation(async (path, body) => {
    expect(path).toBe(endpoints.develop.w4.assignments(DATASET));
    expect(body.row_ids).toEqual([ROWS[2]]);
    const record = recordFor(ROWS[2], body.assignee_id);
    assignments = [...assignments.filter((a) => a.row_id !== ROWS[2]), record];
    return ok({
      created: 1,
      moved: [],
      assignments: [record],
      batch_id: "asgb:1",
    });
  });
  vi.spyOn(axios, "patch").mockImplementation(async (path, body) => {
    const record = assignments.find(
      (a) => path === endpoints.develop.w4.assignment(DATASET, a.id),
    );
    expect(record).toBeTruthy();
    const updated = {
      ...record,
      ...(body.status && { status: body.status }),
      ...(body.assignee_id && { assignee: person(body.assignee_id) }),
    };
    assignments = body.unassign
      ? assignments.filter((a) => a !== record)
      : assignments.map((a) => (a === record ? updated : a));
    return ok({ assignment: body.unassign ? null : updated });
  });
});

afterEach(() => {
  cleanup();
  client.clear();
  setCollabOfferForTest(null);
  clearDataGridFilters(DATASET);
  useDataGridViewStore.setState({ views: {} });
  vi.restoreAllMocks();
});

const mountGrid = () =>
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <DevelopDataV2 datasetId={DATASET} versioned />
        <AssignmentActions />
      </MemoryRouter>
    </QueryClientProvider>,
  );
const tableReads = () =>
  get.mock.calls.filter(
    ([path, config]) =>
      path === endpoints.develop.getDatasetDetail(DATASET) &&
      !config.params.column_config_only,
  );
const displayed = async (ids) =>
  waitFor(
    () => {
      expect(state.api).not.toBeNull();
      const actual = [];
      state.api.forEachNode((node) => actual.push(node.data?.row_id));
      expect(actual).toEqual(ids);
      expect(state.api.getGridOption("context").filteredRowCount).toBe(
        ids.length,
      );
    },
    { timeout: 5000 },
  );
const choose = async (who) => {
  fireEvent.click(await screen.findByTestId("footer-assigned-menu"));
  fireEvent.click(await screen.findByTestId(`footer-assigned-${who}`));
};
const submitTo = async (name) => {
  fireEvent.mouseDown(await screen.findByRole("combobox", { name: "To" }));
  fireEvent.click(await screen.findByRole("option", { name }));
  await waitFor(() =>
    expect(screen.getByTestId("assign-submit")).toBeEnabled(),
  );
  fireEvent.click(screen.getByTestId("assign-submit"));
  await waitFor(() => expect(screen.queryByTestId("assign-dialog")).toBeNull());
};
const pillMenu = async (rowId, action) => {
  const row = await screen.findByTestId(`assignment-${rowId}`);
  fireEvent.click(within(row).getByTestId("assignment-pill"));
  fireEvent.click(await screen.findByTestId(`assignment-menu-${action}`));
};

// This boundary is scripted HTTP, not backend proof. The paired Django test
// sends these exact filters through the real table reader and assignment store.
// Nothing mocks AG Grid, getDataSource, useDataGridView or the assignment hooks.
describe("production assignment-filter refresh", () => {
  it.each([
    ["me", [[0], [0, 2], [2], [], [2], [2]]],
    [OTHER, [[1], [1], [1], [1, 2], [1], []]],
    ["anyone", [[0, 1], [0, 1, 2], [1, 2], [1, 2], [1, 2], [2]]],
    ["nobody", [[2], [], [0], [0], [0], [0, 1]]],
  ])(
    "keeps the selected %s filter live through assignment mutations",
    async (who, stages) => {
      mountGrid();
      await displayed(ROWS);
      expect(state.api.getGridOption("rowModelType")).toBe("serverSide");
      await choose(who);
      await displayed(stages[0].map((i) => ROWS[i]));
      const api = state.api;
      const selected = getDataGridView(DATASET).collab;
      expect(selected.key).toBe("system:assigned_to");
      expect(selected.value).toBe(who);
      const change = async (action, stage) => {
        const before = tableReads().length;
        const revision = getDataGridView(DATASET).hydratedAt;
        await action();
        await waitFor(() =>
          expect(tableReads().length).toBeGreaterThan(before),
        );
        await displayed(stages[stage].map((i) => ROWS[i]));
        expect(state.api).toBe(api);
        expect(getDataGridView(DATASET).collab).toEqual(selected);
        expect(getDataGridView(DATASET).hydratedAt).toBe(revision + 1);
        expect(getDataGridView(FOREIGN).hydratedAt).toBe(17);
        expect(
          client.getQueryState(["dataset-detail", FOREIGN]).isInvalidated,
        ).toBe(false);
        for (const [, { params }] of tableReads().slice(before)) {
          expect(JSON.parse(params.filters)).toEqual(filterFor(who));
        }
        for (const query of client.getQueryCache().findAll({
          queryKey: ["dataset-detail", DATASET],
        })) {
          expect(query.isActive()).toBe(false);
        }
      };
      // Select once above. No subsequent footer click or manual grid refresh.
      await change(async () => {
        fireEvent.click(
          screen.getByRole("button", { name: "Assign third row" }),
        );
        await submitTo("Reviewer");
      }, 1);
      await change(() => {
        const row = screen.getByTestId(`assignment-${ROWS[0]}`);
        fireEvent.click(within(row).getByTestId("assignment-mark-done"));
      }, 2);
      await change(async () => {
        await pillMenu(ROWS[2], "assignee");
        await submitTo("Teammate");
      }, 3);
      await change(() => {
        fireEvent.click(
          screen.getByRole("button", { name: "Reassign with PATCH" }),
        );
      }, 4);
      await change(() => pillMenu(ROWS[1], "unassign"), 5);

      expect(axios.post.mock.calls.map(([, body]) => body)).toEqual([
        { row_ids: [ROWS[2]], assignee_id: ME },
        { row_ids: [ROWS[2]], assignee_id: OTHER },
      ]);
      expect(axios.patch.mock.calls.map(([, body]) => body)).toEqual([
        { status: "done" },
        { assignee_id: ME },
        { unassign: true },
      ]);
      await fetchAssignments(DATASET, { assignee: "me" });
      for (const [, { params }] of get.mock.calls.filter(
        ([path]) => path === endpoints.develop.w4.assignments(DATASET),
      )) {
        expect(params.timezone).toBe(
          Intl.DateTimeFormat().resolvedOptions().timeZone,
        );
      }
    },
    20000,
  );

  it("does not notify or change the selected grid after a refused mutation", async () => {
    mountGrid();
    await displayed(ROWS);
    await choose("me");
    await displayed([ROWS[0]]);
    const before = tableReads().length;
    const view = getDataGridView(DATASET);
    axios.patch.mockRejectedValueOnce({ result: "Assignment change refused." });
    const row = screen.getByTestId(`assignment-${ROWS[0]}`);
    fireEvent.click(within(row).getByTestId("assignment-mark-done"));
    await waitFor(() =>
      expect(notify).toHaveBeenCalledWith("Assignment change refused.", {
        variant: "error",
      }),
    );
    await displayed([ROWS[0]]);
    expect(tableReads()).toHaveLength(before);
    expect(getDataGridView(DATASET)).toBe(view);
  });
});
