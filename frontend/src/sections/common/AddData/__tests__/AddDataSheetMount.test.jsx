/* eslint-disable react/prop-types */
// "From production traces" in Add rows and New dataset only calls
// openAddData(...). The sheet that reads that store has to be mounted once
// in the dashboard layout, or the click closes the drawer and nothing opens.
import { readdirSync, readFileSync, statSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import React from "react";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import {
  closeAddData,
  openAddData,
  useAddDataStore,
} from "src/sections/common/AddData/addDataStore";
import AddDataSheetHost from "src/sections/common/AddData/AddDataSheetHost";
import AddRowDrawer from "src/sections/develop/AddRowDrawer/AddRowDrawer";
import AddDatasetDrawer from "src/sections/develop/AddDatasetDrawer/AddDatasetDrawer";

// The real sheet is covered by AddDataSheet.*.test.jsx; here a stub shows
// what the store asked it to open.
vi.mock("src/sections/common/AddData/AddDataSheet", async () => {
  const { useAddDataStore: useStore } = await import(
    "src/sections/common/AddData/addDataStore"
  );
  return {
    default: function SheetStub() {
      const { open, source, target } = useStore();
      if (!open) return null;
      return (
        <div data-testid="add-data-sheet">
          {JSON.stringify({ source, target })}
        </div>
      );
    },
  };
});

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: {
    HUGGING_FACE_IMPORT: "hugging_face_import",
    SYNTHETIC_DATA: "synthetic_data",
  },
  useFeatureAllowed: () => ({ allowed: false, isFetching: false }),
  useFeatureLocked: () => ({ locked: false }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("src/sections/develop-detail/DataTab/Versions/changeSetStore", () => ({
  useChangeSet: () => ({ addOp: vi.fn(), revert: vi.fn() }),
}));
vi.mock(
  "src/sections/develop-detail/DataTab/DatapointDrawerV2/useRowViewUrl",
  () => ({ default: () => ({ openRow: vi.fn() }) }),
);
vi.mock("src/sections/common/AddData/GenerateRowsDialog", () => ({
  useGenerateRows: { getState: () => ({ open: vi.fn() }) },
}));
vi.mock("src/launch/launchSwitch", () => ({
  addRowsTiles: (options) => options,
  isLaunchBuild: () => false,
  isSurfaceShown: () => true,
}));
vi.mock("src/sections/develop/realBackendCaps", () => ({
  gridWritesClassic: () => true,
}));
vi.mock("src/hooks/use-drawer-stack", () => ({
  coveredDrawerSx: () => ({}),
  useDrawerCovered: () => false,
}));
vi.mock("src/sections/develop/AddRowDrawer/UploadFileModal", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop/AddRowDrawer/SetEmptyRow", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop/AddRowDrawer/AddSDKModal", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop/AddRowDrawer/PasteRowsDialog", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop/AddRowDrawer/CreateSyntheticData", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop/AddRowDrawer/ExistingDatasetModal", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop/AddDatasetDrawer/UploadFileModal", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop/AddDatasetDrawer/ManuallyCreateDataset", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop/AddDatasetDrawer/AddSDKModal", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/TaskSuite/NewTaskSuiteDialog", () => ({
  default: () => null,
}));

afterEach(() => {
  act(() => closeAddData());
  cleanup();
  vi.clearAllMocks();
});

const theme = createTheme({ palette: palette("light") });

function renderAt(path, routePath, ui) {
  return render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route
            path={routePath}
            element={
              <>
                {ui}
                <AddDataSheetHost />
              </>
            }
          />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
}

const sheetRequest = async () =>
  JSON.parse((await screen.findByTestId("add-data-sheet")).textContent);

describe("AddDataSheetMount", () => {
  it("renders nothing until openAddData, then opens the sheet", async () => {
    renderAt("/x", "/x", null);
    expect(screen.queryByTestId("add-data-sheet")).toBeNull();

    act(() => openAddData({ source: { kind: "traces", trace_ids: ["t1"] } }));
    expect(await sheetRequest()).toEqual({
      source: { kind: "traces", trace_ids: ["t1"] },
      target: null,
    });

    act(() => closeAddData());
    await waitFor(() =>
      expect(screen.queryByTestId("add-data-sheet")).toBeNull(),
    );
  });

  it("Add rows → From production traces opens the sheet for this dataset", async () => {
    const onClose = vi.fn();
    renderAt(
      "/dashboard/develop/ds-1",
      "/dashboard/develop/:dataset",
      <AddRowDrawer open onClose={onClose} />,
    );

    fireEvent.click(screen.getByText("From production traces"));

    expect(onClose).toHaveBeenCalled();
    expect(useAddDataStore.getState().open).toBe(true);
    expect(await sheetRequest()).toEqual({
      source: { kind: "sessions" },
      target: { dataset_id: "ds-1" },
    });
  });

  it("New dataset → From production traces opens the sheet for a new conversations dataset", async () => {
    const onClose = vi.fn();
    renderAt(
      "/dashboard/develop",
      "/dashboard/develop",
      <AddDatasetDrawer open onClose={onClose} refreshGrid={vi.fn()} />,
    );

    fireEvent.click(screen.getByText("From production traces"));

    expect(onClose).toHaveBeenCalled();
    expect(await sheetRequest()).toEqual({
      source: { kind: "sessions" },
      target: { new: { name: "", kind: "conversations" } },
    });
  });
});

describe("dashboard shell", () => {
  it("mounts the Add-data sheet exactly once, in the dashboard layout", () => {
    const layout = readFileSync(
      resolve(process.cwd(), "src/layouts/dashboard/index.jsx"),
      "utf8",
    );
    expect(layout.match(/<AddDataSheetHost \/>/g)).toHaveLength(1);
    expect(layout).toContain(
      'import AddDataSheetHost from "src/sections/common/AddData/AddDataSheetHost"',
    );
    const shell = readFileSync(
      resolve(process.cwd(), "src/routes/sections/dashboard.jsx"),
      "utf8",
    );
    expect(shell).not.toMatch(/<AddDataSheet/);

    // No other app file renders a second copy of the sheet.
    const src = resolve(process.cwd(), "src");
    const renderers = readdirSync(src, { recursive: true })
      .map((f) => String(f).replace(/\\/g, "/"))
      .filter(
        (f) =>
          /\.(jsx?|tsx?)$/.test(f) &&
          !/__tests__|\.test\./.test(f) &&
          statSync(resolve(src, f)).isFile(),
      )
      .filter((f) =>
        /<AddDataSheet( |\/|>)/.test(readFileSync(resolve(src, f), "utf8")),
      )
      .map((f) => `src/${f}`);
    expect(renderers).toEqual([
      "src/sections/common/AddData/AddDataSheetHost.jsx",
    ]);
  });
});
