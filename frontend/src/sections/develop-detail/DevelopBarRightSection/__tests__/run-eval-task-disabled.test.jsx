// `Run eval task ▾` (the toolbar's primary) is off exactly when Run prompt
// is: an empty dataset, view-only access, or no Run access. Its menu rows
// (and so ⌘K) follow the button, and the reason is Run prompt's reason.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { getDatasetQueryKey } from "src/api/develop/develop-detail";
import { actionsFor } from "src/sections/common/ux/oneview/ActionBar";
import { useDatasetOriginStore } from "src/sections/develop-detail/states";
import DevelopDataRightSection from "../DevelopDataRightSection";

const fixture = vi.hoisted(() => ({
  role: "Owner",
  can: { edit: true, run: true, download: true },
  noop: () => {},
  Null: () => null,
}));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: fixture.role }),
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: fixture.noop,
}));
vi.mock("src/components/iconify", async (importOriginal) => ({
  ...(await importOriginal()),
  default: fixture.Null,
}));
vi.mock(
  "src/sections/common/Access/useDatasetAccess",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => ({
      can: fixture.can,
      reason: (perm) =>
        perm === "run" && fixture.can.run === false
          ? "Ask an admin for Run access"
          : "",
    }),
  }),
);
vi.mock("src/sections/common/ux/oneview/ViewMenu", async (importOriginal) => ({
  ...(await importOriginal()),
  default: fixture.Null,
}));
vi.mock(
  "src/sections/common/CommandPalette/commandRegistry",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useRegisterCommands: fixture.noop,
  }),
);
vi.mock("src/sections/common/export/ExportDialog", async (importOriginal) => ({
  ...(await importOriginal()),
  DatasetExportDialog: fixture.Null,
}));
vi.mock("src/sections/common/Values/SchemaDrawer", async (importOriginal) => ({
  ...(await importOriginal()),
  default: fixture.Null,
}));
vi.mock(
  "src/sections/develop/AddRowDrawer/AddRowDrawer",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: fixture.Null,
  }),
);
vi.mock(
  "src/sections/develop/AddRowDrawer/EditSyntheticData/SyntheticSummaryDrawer",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: fixture.Null,
  }),
);
vi.mock(
  "src/sections/develop-detail/AddColumn/AddColumnDrawer",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: fixture.Null,
  }),
);
vi.mock(
  "src/sections/develop-detail/DevelopBarRightSection/DevelopDataSelectionActive",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: fixture.Null,
  }),
);
vi.mock(
  "src/sections/develop-detail/DataTab/DataGrid/useDataToolbarView",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => ({
      gridView: { density: "comfortable", setDensity: fixture.noop },
      viewState: {},
      applyView: fixture.noop,
      resetView: fixture.noop,
    }),
  }),
);
vi.mock("src/sections/develop-detail/DataTab/DatasetEvalTaskBridge", () => ({
  default: fixture.Null,
}));

const DATASET = "eval-task-gate";
const pageKey = getDatasetQueryKey(DATASET, 0, [], [], "");
const page = (count) => ({
  data: {
    result: {
      table: Array.from({ length: count }, (_, i) => ({
        row_id: `row-${i + 1}`,
      })),
      column_config: [],
      metadata: {
        total_rows: count,
        dataset_name: "Questions",
        version: { number: 1 },
      },
    },
  },
});
let client;
let openRequest;

beforeEach(() => {
  fixture.role = "Owner";
  fixture.can = { edit: true, run: true, download: true };
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  useDatasetOriginStore.setState({ processingComplete: true });
  const noNetwork = () => {
    throw new Error("Unexpected network in toolbar test");
  };
  vi.stubGlobal("fetch", vi.fn(noNetwork));
  openRequest = vi
    .spyOn(XMLHttpRequest.prototype, "open")
    .mockImplementation(noNetwork);
});

afterEach(() => {
  cleanup();
  client.clear();
  useDatasetOriginStore.setState({ processingComplete: false });
  openRequest.mockRestore();
  vi.unstubAllGlobals();
});

const mountWithRows = async (count) => {
  client.setQueryData(pageKey, page(count));
  renderWithRouter(
    <QueryClientProvider client={client}>
      <Routes>
        <Route
          path="/dashboard/develop/:dataset"
          element={<DevelopDataRightSection />}
        />
      </Routes>
    </QueryClientProvider>,
    { route: `/dashboard/develop/${DATASET}` },
  );
  await act(async () => {});
};
const entry = (id) => actionsFor("grid").find((a) => a.id === id);
const evalRows = () =>
  actionsFor("grid").filter((a) => a.parent === "run-eval-task");
const evalButton = () => screen.getByRole("button", { name: /Run eval task/ });

describe("Run eval task disabled states", () => {
  it("is enabled, with its menu rows, when the dataset has rows and Run access", async () => {
    await mountWithRows(3);
    await waitFor(() => expect(entry("run-prompt").disabled).toBe(false));
    expect(evalButton()).not.toBeDisabled();
    expect(evalRows()).toHaveLength(2);
    evalRows().forEach((row) => expect(row.disabled).toBe(false));
  });

  it("is disabled on an empty dataset with Run prompt's reason", async () => {
    await mountWithRows(0);
    expect(evalButton()).toBeDisabled();
    expect(entry("run-prompt").disabled).toBe(true);
    // The menu rows (and so ⌘K) follow the button, with the same reason.
    evalRows().forEach((row) => {
      expect(row.disabled).toBe(true);
      expect(row.reason).toBe("Add rows first");
    });
  });

  it("is disabled for a view-only role, like Run prompt", async () => {
    fixture.role = "Viewer";
    await mountWithRows(3);
    await waitFor(() => expect(entry("run-prompt").disabled).toBe(true));
    expect(evalButton()).toBeDisabled();
    evalRows().forEach((row) => expect(row.disabled).toBe(true));
  });

  it("is disabled with view-only dataset access (edit off)", async () => {
    fixture.can = { edit: false, run: true, download: true };
    await mountWithRows(3);
    await waitFor(() => expect(entry("run-prompt").disabled).toBe(true));
    expect(evalButton()).toBeDisabled();
    evalRows().forEach((row) => expect(row.disabled).toBe(true));
  });

  it("is disabled without Run access and names that reason", async () => {
    fixture.can = { edit: true, run: false, download: true };
    await mountWithRows(3);
    await waitFor(() => expect(entry("run-prompt").disabled).toBe(true));
    expect(evalButton()).toBeDisabled();
    evalRows().forEach((row) => {
      expect(row.disabled).toBe(true);
      expect(row.reason).toBe("Ask an admin for Run access");
    });
  });
});
