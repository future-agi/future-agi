// Step 18 at 390 px: the "Image added · saved with the next version" note
// shows inside the unsaved changes bar instead of as a toast stacked on top
// of it (together they covered about a third of the screen). Wider screens
// keep the toast, which sits beside the bar there.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";

const h = vi.hoisted(() => ({ enqueue: vi.fn(), close: vi.fn() }));
vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => h.enqueue(...args),
  closeSnackbar: (...args) => h.close(...args),
}));
vi.mock("src/sections/develop/realBackendCaps", () => ({
  datasetCaps: () => ({ pendingChanges: true }),
  gridWritesClassic: () => false,
}));
vi.mock("src/utils/axios", () => ({
  default: { delete: vi.fn() },
  endpoints: { develop: { deleteColumn: () => "x" } },
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));
vi.mock("src/api/develop/dataset-versions", () => ({
  latestOf: () => ({ id: "v1", number: 2 }),
  useDatasetVersions: () => ({ data: [{ id: "v1", number: 2 }] }),
}));
vi.mock("../../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    refreshGrid: vi.fn(),
    gridApi: {
      current: {
        api: {
          getRowNode: () => null,
          getColumn: () => ({
            getColDef: () => ({ headerName: "screenshot" }),
          }),
          ensureColumnVisible: vi.fn(),
        },
      },
    },
  }),
}));
vi.mock("../PendingChangesGate", () => ({ useOpenSaveVersion: () => vi.fn() }));
vi.mock("src/sections/common/ux/KeyHintTooltip", () => ({
  default: ({ children }) => children,
}));

import PendingChangesBar from "../PendingChangesBar";
import { useChangeSetStore } from "../changeSetStore";
import { versionedCellEdit } from "../versionedCellEdit";

const NOTE = "Image added · saved with the next version";

const setWidth = (width) => {
  installViewport(width);
  Object.defineProperty(window, "innerWidth", {
    configurable: true,
    writable: true,
    value: width,
  });
};

const mountBar = () =>
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <MemoryRouter initialEntries={["/d/d1"]}>
        <Routes>
          <Route path="/d/:dataset" element={<PendingChangesBar />} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );

const imageEdit = () =>
  act(() => {
    versionedCellEdit({
      datasetId: "d1",
      fallback: vi.fn(),
      mediaPending: true,
    })({
      type: "cellValueChanged",
      source: "edit",
      newValue: "data:image/png;base64,AAA",
      oldValue: null,
      data: { row_id: "r2" },
      column: { colId: "screenshot", colDef: { dataType: "image" } },
    });
  });

const toasted = () =>
  h.enqueue.mock.calls.some(([message]) => String(message).includes(NOTE));

const originalWidth = window.innerWidth;
const originalMatch = window.matchMedia;
beforeEach(() => {
  h.enqueue.mockReset();
  useChangeSetStore.setState({ sets: {} });
});
afterEach(() => {
  cleanup();
  window.matchMedia = originalMatch;
  Object.defineProperty(window, "innerWidth", {
    configurable: true,
    writable: true,
    value: originalWidth,
  });
});

describe("saved image note on the unsaved bar", () => {
  it("at 390 px reads inside the bar and raises no toast over it", () => {
    setWidth(390);
    mountBar();
    imageEdit();
    const bar = screen.getByRole("status", { name: "Unsaved changes" });
    expect(bar).toHaveTextContent("1 cell edited");
    expect(bar).toHaveTextContent(NOTE);
    expect(toasted()).toBe(false);
  });

  it("at 390 px the note leaves the bar after a few seconds", () => {
    vi.useFakeTimers();
    try {
      setWidth(390);
      mountBar();
      imageEdit();
      expect(screen.getByRole("status")).toHaveTextContent(NOTE);
      act(() => {
        vi.advanceTimersByTime(6000);
      });
      const bar = screen.getByRole("status");
      expect(bar).not.toHaveTextContent(NOTE);
      expect(bar).toHaveTextContent("1 cell edited");
    } finally {
      vi.useRealTimers();
    }
  });

  it("at 390 px still toasts when no unsaved bar is on the page", () => {
    setWidth(390);
    imageEdit();
    expect(toasted()).toBe(true);
  });

  it("at 1440 px keeps the toast, which sits beside the bar", () => {
    setWidth(1440);
    mountBar();
    imageEdit();
    expect(toasted()).toBe(true);
    expect(screen.getByRole("status")).not.toHaveTextContent(NOTE);
  });
});
