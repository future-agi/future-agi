/* eslint-disable react/prop-types */
// Go-live: the blank-row tile follows the Row view's write mode. When field
// edits go through update_cell_value/ (classic), a staged `new-` row could
// never take a value, so the tile persists through add_empty_rows instead.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { palette } from "src/theme/palette";
import AddRowDrawer from "../AddRowDrawer";

const h = vi.hoisted(() => ({
  addOp: vi.fn(),
  openRow: vi.fn(),
  classicWrites: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { HUGGING_FACE_IMPORT: "hugging_face_import" },
  useFeatureAllowed: () => ({ allowed: false, isFetching: false }),
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));
vi.mock("src/sections/common/AddData/addDataStore", () => ({
  openAddData: vi.fn(),
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("src/sections/develop-detail/DataTab/Versions/changeSetStore", () => ({
  useChangeSet: () => ({ addOp: h.addOp, revert: vi.fn() }),
}));
vi.mock(
  "src/sections/develop-detail/DataTab/DatapointDrawerV2/useRowViewUrl",
  () => ({ default: () => ({ openRow: h.openRow }) }),
);
vi.mock("src/sections/common/AddData/GenerateRowsDialog", () => ({
  useGenerateRows: { getState: () => ({ open: vi.fn() }) },
}));
vi.mock("src/launch/launchSwitch", () => ({
  addRowsTiles: (options) => options,
  isLaunchBuild: () => false,
  isSurfaceShown: () => true,
}));
// The capability says versioned (dataset.versions claimed and shown), as in
// a launch build; only the shared write-mode gate differs per case.
vi.mock("src/sections/develop/realBackendCaps", () => ({
  gridWritesClassic: () => false,
}));
vi.mock(
  "src/sections/develop-detail/DataTab/dataAccessGate",
  async (importOriginal) => ({
    ...(await importOriginal()),
    usesClassicDatasetWrites: (...args) => h.classicWrites(...args),
  }),
);
vi.mock("src/hooks/use-drawer-stack", () => ({
  coveredDrawerSx: () => ({}),
  useDrawerCovered: () => false,
}));
vi.mock("../UploadFileModal", () => ({ default: () => null }));
vi.mock("../SetEmptyRow", () => ({
  default: ({ open }) => (open ? <div data-testid="set-empty-row" /> : null),
}));
vi.mock("../AddSDKModal", () => ({ default: () => null }));
vi.mock("../PasteRowsDialog", () => ({ default: () => null }));
vi.mock("../CreateSyntheticData", () => ({ default: () => null }));
vi.mock("../ExistingDatasetModal", () => ({ default: () => null }));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const renderDrawer = (props = {}) =>
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <MemoryRouter initialEntries={["/datasets/ds-1"]}>
        <Routes>
          <Route
            path="/datasets/:dataset"
            element={<AddRowDrawer open onClose={vi.fn()} {...props} />}
          />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );

describe("AddRowDrawer blank row write mode", () => {
  it("persists through add_empty_rows when field edits are classic", () => {
    h.classicWrites.mockReturnValue(true);
    renderDrawer();

    fireEvent.click(screen.getByRole("button", { name: /Add a blank row/ }));

    expect(h.classicWrites).toHaveBeenCalledWith(
      false,
      expect.objectContaining({ develop: expect.any(Object) }),
    );
    expect(screen.getByTestId("set-empty-row")).toBeInTheDocument();
    expect(h.addOp).not.toHaveBeenCalled();
    expect(h.openRow).not.toHaveBeenCalled();
  });

  it("stages a pending row when versioned writes are on", () => {
    h.classicWrites.mockReturnValue(false);
    renderDrawer();

    fireEvent.click(screen.getByRole("button", { name: /Add a blank row/ }));

    expect(h.addOp).toHaveBeenCalledWith(
      expect.objectContaining({ op: "add_row", cells: {} }),
    );
    expect(h.openRow).toHaveBeenCalledWith(expect.stringMatching(/^new-/));
    expect(screen.queryByTestId("set-empty-row")).not.toBeInTheDocument();
  });

  it("blocks adding blank rows when readOnly is true", () => {
    h.classicWrites.mockReturnValue(true);
    renderDrawer({ readOnly: true });

    fireEvent.click(screen.getByRole("button", { name: /Add a blank row/ }));

    expect(screen.queryByTestId("set-empty-row")).not.toBeInTheDocument();
    expect(h.addOp).not.toHaveBeenCalled();
    expect(h.openRow).not.toHaveBeenCalled();
  });
});
