import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";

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
  latestOf: () => undefined,
  useDatasetVersions: () => ({ data: [] }),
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

const theme = createTheme({ palette: palette("light") });
const mount = () =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={["/d/d1"]}>
        <Routes>
          <Route path="/d/:dataset" element={<PendingChangesBar />} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );

const original = window.matchMedia;
beforeEach(() => {
  useChangeSetStore.setState({ sets: {} });
  installViewport(1024);
});
afterEach(() => {
  cleanup();
  window.matchMedia = original;
});

describe("Discard confirm for a dataset with no saved version", () => {
  it("names no version instead of ending on a bare v", async () => {
    addRows(2);
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog.textContent).not.toMatch(/returns to v\./);
    expect(dialog.textContent).toMatch(
      /Your 2 new rows are removed and the dataset returns to its last saved state\./,
    );
  });
});
