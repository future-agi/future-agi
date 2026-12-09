// @vitest-environment jsdom
/* eslint-disable react/prop-types */
// The Save version dialog reports its own problems inline. A saved version
// it can't read rows from only costs it the saved labels, so no red toast
// covers the dialog, and a failed save shows in the dialog, not as a toast.
import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  MutationCache,
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import { palette } from "src/theme/palette";
import { handleError } from "src/utils/queryErrorHandler";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";
import { useChangeSetStore, useCreatedColumnsStore } from "../changeSetStore";
import SaveVersionDialog from "../SaveVersionDialog";

const io = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => io.get(...args),
    post: (...args) => io.post(...args),
  },
  endpoints: {
    develop: {
      versions: {
        list: (datasetId) => `/model-hub/datasets/${datasetId}/versions/`,
        table: (datasetId, versionId) =>
          `/model-hub/datasets/${datasetId}/versions/${versionId}/table/`,
      },
    },
  },
}));
vi.mock("src/api/develop/row-view", () => ({
  rowViewKeys: { all: (id) => ["develop", "row-view", id] },
}));
vi.mock("src/sections/develop/realBackendCaps", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, datasetCaps: () => actual.datasetCaps(false) };
});
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { name: "Ada" } }),
}));
// The grid knows the edited row and column by the names it shows.
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    gridApi: {
      current: {
        api: {
          getRowNode: (id) => (id === "row-1" ? { data: { order: 1 } } : null),
          getColumn: (id) =>
            id === "col-1"
              ? { getColDef: () => ({ headerName: "question" }) }
              : null,
        },
      },
    },
  }),
}));
vi.mock("src/sections/develop-detail/DataTab/DataGrid/useDataGridView", () => ({
  useDataGridView: () => ({ setRowIds: vi.fn() }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/sections/common/ux/KeyHintTooltip", () => ({
  KeyHintTitle: () => null,
}));
vi.mock("src/sections/common/RowPanel/ShortcutSheet", () => ({
  KeyCap: ({ children }) => <span>{children}</span>,
}));
vi.mock("src/sections/common/Datasets/VersionChip", () => ({
  VersionNumber: ({ number }) => <span>{`v${number}`}</span>,
}));

const DS = "dataset-save-inline";
const TABLE_URL = `/model-hub/datasets/${DS}/versions/v1/table/`;
const NO_SNAPSHOT = "Dataset version has no row snapshot";

const versionsPage = {
  data: {
    status: true,
    result: {
      dataset_id: DS,
      versions: [{ id: "v1", number: 1, is_latest: true, tags: [] }],
      limit: 100,
      offset: 0,
      has_more: false,
    },
  },
};

let client;
function Providers({ children }) {
  return (
    <QueryClientProvider client={client}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        {children}
      </ThemeProvider>
    </QueryClientProvider>
  );
}
Providers.propTypes = { children: PropTypes.node };

const mount = (width) => {
  installViewport(width);
  return render(<SaveVersionDialog open datasetId={DS} onClose={vi.fn()} />, {
    wrapper: Providers,
  });
};

// The read of the latest version's rows (v1). Before the version list loads,
// the dialog also holds a disabled read keyed on no version, which stays
// pending, so the lookup names v1.
const rowsQueryStatus = () =>
  client
    .getQueryCache()
    .findAll({ queryKey: ["develop", "dataset-version-rows", DS, "v1"] })[0]
    ?.state?.status;

const original = window.matchMedia;
beforeEach(() => {
  // The app's client: a failed read or write toasts unless its caller
  // reports the failure itself.
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false } },
  });
  vi.mocked(enqueueSnackbar).mockClear();
  io.get.mockReset().mockImplementation(async (url) => {
    // The axios interceptor rejects with the body plus its status.
    if (url === TABLE_URL)
      return Promise.reject({
        status: false,
        result: NO_SNAPSHOT,
        statusCode: 409,
      });
    return versionsPage;
  });
  io.post.mockReset();
  useChangeSetStore.setState({
    sets: {
      [DS]: {
        baseVersionId: "v1",
        ops: [
          {
            id: "op_1",
            op: "update_cell",
            row_id: "row-1",
            column_id: "col-1",
            before: "How do I reset",
            value: "How do I reset it",
          },
        ],
      },
    },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  useChangeSetStore.setState({ sets: {} });
  useCreatedColumnsStore.setState({ cols: {} });
  window.matchMedia = original;
});

describe("Save version on a version without saved rows", () => {
  it.each([1440, 390])(
    "shows no toast over the dialog and keeps Save ready at %i px",
    async (width) => {
      mount(width);
      await waitFor(() =>
        expect(io.get).toHaveBeenCalledWith(TABLE_URL, expect.anything()),
      );
      await waitFor(() => expect(rowsQueryStatus()).toBe("error"));

      expect(enqueueSnackbar).not.toHaveBeenCalled();
      const dialog = screen.getByRole("dialog");
      expect(dialog.textContent).not.toMatch(/row snapshot/i);
      expect(within(dialog).queryByRole("alert")).toBeNull();
      // The list names the change as the grid shows it.
      expect(within(dialog).getByText("Row 2")).toBeTruthy();
      expect(within(dialog).getByText("question")).toBeTruthy();
      expect(screen.getByTestId("save-version-submit")).toBeEnabled();
    },
  );
});

describe("Save version failures", () => {
  it("explains a refused save inside the dialog, with no toast", async () => {
    io.post.mockRejectedValue({
      status: false,
      result: "That tag is taken by another dataset.",
      statusCode: 400,
    });
    mount(1440);
    fireEvent.click(screen.getByTestId("save-version-submit"));

    const alert = await within(screen.getByRole("dialog")).findByRole("alert");
    expect(alert).toHaveTextContent("That tag is taken by another dataset.");
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("shows each field message of a refused save inside the dialog", async () => {
    io.post.mockRejectedValue({
      status: false,
      result: { description: ["Keep the description under 500 characters."] },
      statusCode: 400,
    });
    mount(390);
    fireEvent.click(screen.getByTestId("save-version-submit"));

    const alert = await within(screen.getByRole("dialog")).findByRole("alert");
    expect(alert).toHaveTextContent(
      "Keep the description under 500 characters.",
    );
    expect(alert).not.toHaveTextContent("Couldn't save the version.");
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("shows a coded refusal's message without its code", async () => {
    io.post.mockRejectedValue({
      status: false,
      result: {
        error_code: "WORKSPACE_READ_ONLY",
        message: "This workspace is read-only for you.",
      },
      statusCode: 403,
    });
    mount(390);
    fireEvent.click(screen.getByTestId("save-version-submit"));

    const alert = await within(screen.getByRole("dialog")).findByRole("alert");
    expect(alert).toHaveTextContent("This workspace is read-only for you.");
    expect(alert).not.toHaveTextContent("WORKSPACE_READ_ONLY");
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });
});
