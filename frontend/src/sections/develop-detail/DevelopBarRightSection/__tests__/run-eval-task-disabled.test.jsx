// The dataset toolbar does not render a `Run eval task` button or register
// `run-eval-task` actions in any state, while `Run prompt` follows rows and
// dataset access gates.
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
const expectNoEvalTaskButton = () => {
  expect(screen.queryByRole("button", { name: /Run eval task/i })).toBeNull();
  expect(entry("run-eval-task")).toBeUndefined();
  expect(evalRows()).toHaveLength(0);
};

describe("dataset toolbar has no Run eval task button", () => {
  it("omits Run eval task even when the dataset has rows and full Run access", async () => {
    await mountWithRows(3);
    await waitFor(() => expect(entry("run-prompt").disabled).toBe(false));
    expectNoEvalTaskButton();
  });

  it("omits Run eval task and disables Run prompt on an empty dataset", async () => {
    await mountWithRows(0);
    expect(entry("run-prompt").disabled).toBe(true);
    expect(entry("run-prompt").reason).toBe("Add rows first");
    expectNoEvalTaskButton();
  });

  it("omits Run eval task and disables Run prompt for a view-only role", async () => {
    fixture.role = "Viewer";
    await mountWithRows(3);
    await waitFor(() => expect(entry("run-prompt").disabled).toBe(true));
    expectNoEvalTaskButton();
  });

  it("omits Run eval task and disables Run prompt with view-only dataset access", async () => {
    fixture.can = { edit: false, run: true, download: true };
    await mountWithRows(3);
    await waitFor(() => expect(entry("run-prompt").disabled).toBe(true));
    expectNoEvalTaskButton();
  });

  it("omits Run eval task and disables Run prompt without Run access", async () => {
    fixture.can = { edit: true, run: false, download: true };
    await mountWithRows(3);
    await waitFor(() => expect(entry("run-prompt").disabled).toBe(true));
    expect(entry("run-prompt").reason).toBe("Ask an admin for Run access");
    expectNoEvalTaskButton();
  });
});
