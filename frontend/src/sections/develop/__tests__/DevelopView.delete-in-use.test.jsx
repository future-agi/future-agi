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

const h = vi.hoisted(() => ({
  data: null,
  delete: vi.fn(),
  notify: vi.fn(),
  finishUndo: null,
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
  datasetCaps: () => ({ real: true, searchScope: "name" }),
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
  ViewMenu: h.Null,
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

// The list's count is stale (0) while the server knows experiments now use
// it: the confirm offers Delete, and the server answers 409 dataset_in_use.
const USED_DATASET = {
  id: "dataset-used",
  name: "Golden dataset",
  numberOfExperiments: 0,
};
const UNUSED_DATASET = {
  id: "dataset-unused",
  name: "Scratch dataset",
  numberOfExperiments: 0,
};
const SERVER_MESSAGE =
  "This dataset is used by 2 experiments. Delete those experiments first, then delete the dataset.";
const GENERIC_FAILURE = "Couldn't delete. The dataset is back in the list.";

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

describe("dataset list delete refusal handling", () => {
  it("shows the server message for a 409 dataset_in_use refusal and keeps the dataset in the list", async () => {
    h.delete.mockRejectedValueOnce({
      statusCode: 409,
      status: false,
      type: "conflict",
      code: "dataset_in_use",
      message: SERVER_MESSAGE,
      detail: SERVER_MESSAGE,
      error: SERVER_MESSAGE,
      result: SERVER_MESSAGE,
      details: { experiment_count: ["2"] },
    });

    mount();
    await confirmAndFinishDelete(USED_DATASET);

    await waitFor(() =>
      expect(h.notify).toHaveBeenCalledWith(SERVER_MESSAGE, {
        variant: "error",
        key: "dataset-delete-failed",
      }),
    );
    expect(screen.getByLabelText(USED_DATASET.name)).toBeInTheDocument();
  });

  it("reads the server message from a raw axios 409 dataset_in_use response", async () => {
    h.delete.mockRejectedValueOnce({
      message: "Request failed with status code 409",
      response: {
        status: 409,
        data: {
          code: "dataset_in_use",
          message: SERVER_MESSAGE,
          detail: SERVER_MESSAGE,
          result: SERVER_MESSAGE,
        },
      },
    });

    mount();
    await confirmAndFinishDelete(USED_DATASET);

    await waitFor(() =>
      expect(h.notify).toHaveBeenCalledWith(SERVER_MESSAGE, {
        variant: "error",
        key: "dataset-delete-failed",
      }),
    );
    expect(screen.getByLabelText(USED_DATASET.name)).toBeInTheDocument();
  });

  it("keeps the generic message for other delete failures", async () => {
    h.delete.mockRejectedValueOnce({
      statusCode: 500,
      code: "server_error",
      message: "Internal failure",
    });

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

  it("keeps the generic message for a 409 with a different error code", async () => {
    h.delete.mockRejectedValueOnce({
      statusCode: 409,
      code: "conflict",
      message: "Unrelated conflict",
    });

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
