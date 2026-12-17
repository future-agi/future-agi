// The unsaved changes bar is opaque in dark mode, so the grid and its footer
// do not show through it, and toasts are lifted clear of it, so they do not
// cover Discard or Review & save version.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";
import { measureToastPlacement } from "src/components/snackbar/toastPlacement";

const h = vi.hoisted(() => ({ save: vi.fn() }));
vi.mock("src/sections/develop/realBackendCaps", () => ({
  datasetCaps: () => ({ pendingChanges: true }),
}));
vi.mock("src/utils/axios", () => ({
  default: { delete: vi.fn() },
  endpoints: { develop: { deleteColumn: () => "x" } },
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));
vi.mock("src/api/develop/dataset-versions", () => ({
  latestOf: () => ({ id: "v1", number: 4 }),
  useDatasetVersions: () => ({ data: [{ id: "v1", number: 4 }] }),
}));
vi.mock("../../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("../PendingChangesGate", () => ({
  useOpenSaveVersion: () => h.save,
}));
vi.mock("src/sections/common/ux/KeyHintTooltip", () => ({
  default: ({ children }) => children,
}));

import PendingChangesBar from "../PendingChangesBar";
import { useChangeSetStore } from "../changeSetStore";

const addRows = (n) =>
  act(() => {
    for (let i = 0; i < n; i += 1)
      useChangeSetStore
        .getState()
        .addOp("d1", { op: "add_row", temp_id: `new-${i}`, cells: {} });
  });

const mount = (mode) =>
  render(
    <ThemeProvider theme={createTheme({ palette: palette(mode) })}>
      <MemoryRouter initialEntries={["/d/d1"]}>
        <Routes>
          <Route path="/d/:dataset" element={<PendingChangesBar />} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );

const original = window.matchMedia;
beforeEach(() => useChangeSetStore.setState({ sets: {} }));
afterEach(() => {
  cleanup();
  window.matchMedia = original;
});

describe("unsaved changes bar in dark mode", () => {
  it("has a solid background, not a see-through tint", () => {
    installViewport(1440);
    addRows(2);
    mount("dark");
    const bar = screen.getByRole("status", { name: "Unsaved changes" });
    const bg = getComputedStyle(bar).backgroundColor;
    expect(bg).not.toBe("");
    expect(bg).not.toBe("transparent");
    expect(bg).not.toMatch(/rgba\(/);
    expect(
      screen.getByRole("button", { name: "Review & save version" }),
    ).toBeTruthy();
  });
});

describe("toasts and the unsaved changes bar at 1440 px", () => {
  it.each(["light", "dark"])(
    "lifts the toast column above the bar (%s)",
    (mode) => {
      installViewport(1440);
      addRows(2);
      mount(mode);
      const bar = screen.getByRole("status", { name: "Unsaved changes" });
      const h = window.innerHeight;
      const vw = document.documentElement.clientWidth || window.innerWidth;
      const edge = vw - 16;
      // The bar's right end (Review & save version) runs under the toast
      // column at the bottom right.
      bar.getBoundingClientRect = () => ({
        top: h - 52,
        bottom: h - 8,
        left: edge - 600,
        right: edge - 60,
        width: 540,
        height: 44,
        x: edge - 600,
        y: h - 52,
      });
      const { lift } = measureToastPlacement(document, window);
      expect(lift).toBeGreaterThanOrEqual(52);
    },
  );
});
