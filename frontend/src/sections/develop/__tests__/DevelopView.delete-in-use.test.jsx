import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { evalPresentationTheme } from "src/sections/evals/components/__tests__/evalPresentationTheme";
import DevelopView from "../DevelopView";
import { normalizeDatasetRow } from "../hooks/useDatasetsList";

const h = vi.hoisted(() => ({
  data: null,
  delete: vi.fn(),
  notify: vi.fn(),
  finishUndo: null,
  viewMenu: null,
  noop: () => {},
  Null: () => null,
}));
vi.mock("src/utils/axios", () => ({
  default: { delete: h.delete },
  endpoints: { develop: { deleteDataset: () => "/datasets/delete" } },
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: h.noop,
  handleOnDocsClicked: h.noop,
  Events: {},
  PropertyName: {},
}));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => ({ role: "Owner" }) }));
vi.mock("src/components/iconify", () => ({ default: h.Null }));
vi.mock("src/components/svg-color", () => ({ default: h.Null }));
vi.mock("../hooks/useDatasetListQuery", () => ({
  useDatasetListQuery: () => ({
    data: h.data,
    isLoading: false,
    isError: false,
    refetch: h.noop,
  }),
  queryErrorSentence: () => null,
}));
vi.mock("../realBackendCaps", async (original) => ({
  ...(await original()),
  datasetCaps: () => ({
    real: true,
    listSavedViews: true,
    searchScope: "name",
  }),
}));
vi.mock("../hooks/useDatasetStars", () => ({ default: h.noop }));
vi.mock("../hooks/useGroupCollapse", () => ({ default: () => [[], h.noop] }));
vi.mock("../organize/useDatasetOrganize", () => ({
  default: () => ({ openFor: h.noop }),
}));
vi.mock("../organize/useFolderActions", () => ({ default: () => ({}) }));
vi.mock("../organize/realFolderApi", () => ({
  useRealFolderInventory: () => ({}),
}));
vi.mock("src/api/develop/dataset-org", () => ({
  useDatasetStar: () => ({ mutateAsync: h.noop }),
  errorSentence: () => "Unexpected error",
}));
vi.mock("src/sections/common/ux/oneview/useColumnLayout", () => ({
  default: () => ({
    columns: [],
    catalog: [],
    visibleIds: ["name"],
    canMoveBy: () => ({ ok: false }),
  }),
}));
vi.mock("src/sections/common/ux/oneview/ViewMenu", () => ({
  ViewMenu: (props) => {
    h.viewMenu = props;
    return null;
  },
}));
vi.mock("src/sections/common/ux/viewState", async () => {
  const { useCallback, useState } = await import("react");
  return {
    useViewUrlState: (defaults) => {
      const [view, setView] = useState(defaults);
      const update = useCallback(
        (patch) => setView((previous) => ({ ...previous, ...patch })),
        [],
      );
      return [view, update];
    },
  };
});
vi.mock("src/sections/common/ux/useShortcuts", () => ({
  default: h.noop,
  openShortcutSheet: h.noop,
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: h.noop,
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: h.notify }));
vi.mock("src/sections/develop-detail/states", () => ({
  useRunExperimentStore: {},
}));
vi.mock("src/sections/develop-detail/Common/ConfigureDatasetModal", () => ({
  default: h.Null,
}));
vi.mock("src/sections/develop-detail/BaseColumnsDrawer", () => ({
  default: h.Null,
}));
vi.mock("src/sections/develop-detail/DataTab/Versions/classicWrites", () => ({
  cloneDatasetClassic: h.noop,
  refusalSentence: h.noop,
}));
vi.mock("src/sections/common/export/ExportDialog", () => ({
  DatasetExportDialog: h.Null,
}));
vi.mock("../AddDatasetDrawer/AddDatasetDrawer", () => ({ default: h.Null }));
vi.mock("../DuplicateDataset/DuplicateDataset", () => ({ default: h.Null }));
vi.mock("../organize/DatasetSettingsDialog", () => ({ default: h.Null }));
vi.mock("../DatasetListCells", () => ({ RowMenuList: h.Null }));
vi.mock("../datasetListColumns", () => ({
  datasetListColumns: () => [{ id: "name", accessorKey: "name", header: "Name" }],
}));
vi.mock("../organize/DatasetListControls", () => ({
  DatasetFilterChips: h.Null,
  DatasetListControls: h.Null,
}));
vi.mock("../organize/FolderRail", () => ({ default: h.Null }));
vi.mock("../organize/FolderBreadcrumb", () => ({ default: h.Null }));
vi.mock("../organize/orgColumns", () => ({ datasetOrgColumns: () => [] }));

/* eslint-disable react/prop-types */
vi.mock("src/sections/common/ux/KeyHintTooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("../organize/FolderDnd", () => ({
  FolderDndProvider: ({ children }) => children,
}));
vi.mock("src/components/data-table", async () => ({
  DataTable: (await import("src/components/data-table/DataTable")).default,
  DataTablePagination: (
    await import("src/components/data-table/DataTablePagination")
  ).default,
}));
vi.mock("@mui/x-data-grid", () => ({
  DataGrid: ({ rows, getRowId, rowSelectionModel, onRowSelectionModelChange }) => (
    <section aria-label="Dataset rows">
      {rows.map((row) => (
        <label key={getRowId(row)}>
          <input
            type="checkbox"
            checked={rowSelectionModel.includes(getRowId(row))}
            onChange={(event) =>
              onRowSelectionModelChange(
                event.target.checked
                  ? [...rowSelectionModel, getRowId(row)]
                  : rowSelectionModel.filter((id) => id !== getRowId(row)),
              )
            }
          />
          {row.name}
        </label>
      ))}
    </section>
  ),
}));
/* eslint-enable react/prop-types */

// A row as GetDatasetsView sends it (model_hub/views/develop_dataset.py),
// read the way the list reads it.
const rowOf = (id, name, experiments) =>
  normalizeDatasetRow({
    id,
    name,
    number_of_datapoints: 42,
    number_of_experiments: experiments,
    number_of_optimisations: 0,
    derived_datasets: 0,
    created_at: "2026-12-20 09:30",
    dataset_type: "GenerativeLLM",
    source: "build",
    updated_at: "2026-12-20T09:30:00Z",
  });
const USED_DATASET = rowOf(
  "11111111-1111-4111-8111-111111111111",
  "Golden dataset",
  2,
);
const UNUSED_DATASET = rowOf(
  "22222222-2222-4222-8222-222222222222",
  "Scratch dataset",
  0,
);
const GENERIC_FAILURE = "Couldn't delete. The dataset is back in the list.";
// The error body DeleteDatasetView answers (build_error_envelope), as the
// app's axios rejects with it.
const refusal = (statusCode, type, code, message) => ({
  statusCode,
  status: false,
  type,
  code,
  detail: message,
  message,
  error: message,
  result: message,
});

let client;
function mount(items = [USED_DATASET, UNUSED_DATASET]) {
  h.data = { items, total: items.length };
  return render(
    <QueryClientProvider client={client}>
      <DevelopView />
    </QueryClientProvider>,
    { theme: evalPresentationTheme("light") },
  );
}

async function confirmAndFinishDelete(row) {
  fireEvent.click(screen.getByLabelText(row.name));
  fireEvent.click(screen.getByRole("button", { name: "Delete 1", exact: true }));
  const dialog = screen.getByRole("dialog");
  fireEvent.click(
    within(dialog).getByRole("button", { name: "Delete", exact: true }),
  );
  expect(screen.queryByLabelText(row.name)).not.toBeInTheDocument();
  await act(async () => h.finishUndo(false));
}

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  h.delete.mockReset();
  h.finishUndo = null;
  h.notify.mockReset().mockImplementation(() => ({
    undone: new Promise((resolve) => {
      h.finishUndo = resolve;
    }),
  }));
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
});

describe("deleting a dataset that has experiments", () => {
  it("names the experiments that go with it and sends the delete", async () => {
    h.delete.mockResolvedValueOnce({
      data: { status: true, result: "1 datasets deleted successfully" },
    });

    mount();
    fireEvent.click(screen.getByLabelText(USED_DATASET.name));
    fireEvent.click(
      screen.getByRole("button", { name: "Delete 1", exact: true }),
    );
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent('Delete "Golden dataset"?');
    expect(dialog).toHaveTextContent(
      "2 experiments on this dataset will be deleted too.",
    );
    const confirm = within(dialog).getByRole("button", {
      name: "Delete",
      exact: true,
    });
    expect(confirm).toBeEnabled();
    fireEvent.click(confirm);
    // Nothing is sent until the Undo window ends.
    expect(h.delete).not.toHaveBeenCalled();
    await act(async () => h.finishUndo(false));

    await waitFor(() =>
      expect(h.delete).toHaveBeenCalledExactlyOnceWith("/datasets/delete", {
        data: { dataset_ids: [USED_DATASET.id] },
      }),
    );
    expect(h.notify).not.toHaveBeenCalledWith(
      GENERIC_FAILURE,
      expect.anything(),
    );
  });

  it("says nothing about experiments on a dataset without any", () => {
    mount();
    fireEvent.click(screen.getByLabelText(UNUSED_DATASET.name));
    fireEvent.click(
      screen.getByRole("button", { name: "Delete 1", exact: true }),
    );
    expect(screen.getByRole("dialog")).not.toHaveTextContent("experiment");
  });
});

// The delete is sent only when the Undo window ends. A tab closed before that
// would never send it, so the browser asks first.
describe("closing the tab while a delete waits", () => {
  const leavingAsks = () => {
    const event = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(event);
    return event.defaultPrevented;
  };
  const confirmDelete = (row) => {
    fireEvent.click(screen.getByLabelText(row.name));
    fireEvent.click(
      screen.getByRole("button", { name: "Delete 1", exact: true }),
    );
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Delete",
        exact: true,
      }),
    );
  };

  it("asks until the server has answered, and not before a delete", async () => {
    let answer;
    h.delete.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    mount();
    expect(leavingAsks()).toBe(false);

    confirmDelete(UNUSED_DATASET);
    expect(leavingAsks()).toBe(true);

    await act(async () => h.finishUndo(false));
    expect(h.delete).toHaveBeenCalledTimes(1);
    expect(leavingAsks()).toBe(true);

    await act(async () => answer({ data: { status: true } }));
    expect(leavingAsks()).toBe(false);
  });

  it("stops asking after Undo", async () => {
    mount();
    confirmDelete(UNUSED_DATASET);
    expect(leavingAsks()).toBe(true);

    await act(async () => h.finishUndo(true));
    expect(leavingAsks()).toBe(false);
    expect(h.delete).not.toHaveBeenCalled();
  });
});

describe("dataset list delete failure handling", () => {
  it("keeps the dataset in the list when the server fails", async () => {
    h.delete.mockRejectedValueOnce(
      refusal(
        500,
        "server_error",
        "server_error",
        "Unable to delete dataset. Please try again.",
      ),
    );

    mount();
    await confirmAndFinishDelete(UNUSED_DATASET);

    await waitFor(() =>
      expect(h.notify).toHaveBeenCalledWith(GENERIC_FAILURE, {
        variant: "error",
        key: "dataset-delete-failed",
      }),
    );
    expect(screen.getByLabelText(UNUSED_DATASET.name)).toBeInTheDocument();
  });

  it("keeps the generic message for a dataset the server no longer finds", async () => {
    h.delete.mockRejectedValueOnce(
      refusal(
        400,
        "validation_error",
        "invalid",
        `No datasets were found.: ${UNUSED_DATASET.id}`,
      ),
    );

    mount();
    await confirmAndFinishDelete(UNUSED_DATASET);

    await waitFor(() =>
      expect(h.notify).toHaveBeenCalledWith(GENERIC_FAILURE, {
        variant: "error",
        key: "dataset-delete-failed",
      }),
    );
    expect(screen.getByLabelText(UNUSED_DATASET.name)).toBeInTheDocument();
  });
});

// The server keeps the list's views for the workspace
// (model_hub/services/dataset_list_views.py), so an editor may share one.
it("offers sharing on the list's saved views", () => {
  mount();
  expect(h.viewMenu.savedViews).toBeDefined();
  expect(h.viewMenu.savedViews.canShare).toBe(true);
});
