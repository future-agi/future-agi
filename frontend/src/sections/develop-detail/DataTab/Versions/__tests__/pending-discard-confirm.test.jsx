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

const pendingOps = () => useChangeSetStore.getState().sets.d1?.ops ?? [];

describe("Discard on the unsaved changes bar asks first", () => {
  it("does not drop the edits until the dialog's Discard is confirmed", async () => {
    addRows(3);
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Discard 3 unsaved changes?")).toBeTruthy();
    expect(pendingOps()).toHaveLength(3);
    expect(screen.getByRole("status", { hidden: true })).toBeTruthy();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Discard changes" }),
    );
    await waitFor(() => expect(pendingOps()).toHaveLength(0));
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("keeps the edits when the dialog is cancelled or closed", async () => {
    addRows(2);
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    let dialog = await screen.findByRole("dialog");
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Keep editing" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(pendingOps()).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    dialog = await screen.findByRole("dialog");
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Close dialog" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(pendingOps()).toHaveLength(2);
  });

  it("puts keyboard focus inside the dialog and reaches its Discard button", async () => {
    const user = userEvent.setup();
    addRows(3);
    mount();
    const opener = screen.getByRole("button", { name: "Discard" });
    opener.focus();
    await user.keyboard("{Enter}");
    const dialog = await screen.findByRole("dialog");
    // MUI's focus trap lives on the modal root, which wraps the dialog.
    const trap = dialog.closest(".MuiDialog-root");
    await waitFor(() =>
      expect(trap.contains(document.activeElement)).toBe(true),
    );
    const confirm = within(dialog).getByRole("button", {
      name: "Discard changes",
    });
    // Tab walks the dialog's own controls and wraps inside it (a focus trap).
    const seen = new Set();
    for (let i = 0; i < 8 && !seen.has(confirm); i += 1) {
      await user.tab();
      expect(trap.contains(document.activeElement)).toBe(true);
      seen.add(document.activeElement);
    }
    expect(seen.has(confirm)).toBe(true);
    expect(pendingOps()).toHaveLength(3);
    await user.keyboard("{Enter}");
    await waitFor(() => expect(pendingOps()).toHaveLength(0));
  });

  it("closes the dialog with Escape and keeps the edits", async () => {
    const user = userEvent.setup();
    addRows(1);
    mount();
    await user.click(screen.getByRole("button", { name: "Discard" }));
    await screen.findByRole("dialog");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(pendingOps()).toHaveLength(1);
  });

  it("names what is lost and where the dataset returns", async () => {
    act(() => {
      ["c1", "c2"].forEach((col) =>
        useChangeSetStore.getState().addOp("d1", {
          op: "update_cell",
          row_id: "r1",
          column_id: col,
          value: `new ${col}`,
          before: "old",
        }),
      );
    });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Discard 2 unsaved changes?",
    });
    expect(dialog).toHaveTextContent(
      "Your edits to 2 cells are removed and the dataset returns to v4.",
    );
    expect(dialog).toHaveTextContent("This can't be undone.");
    expect(dialog.textContent).not.toMatch(/2 edited\./);
    expect(
      within(dialog).getByRole("button", { name: "Keep editing" }),
    ).toBeTruthy();
    expect(
      within(dialog).getByRole("button", { name: "Discard changes" }),
    ).toBeTruthy();
    expect(within(dialog).queryByRole("button", { name: "Cancel" })).toBeNull();
  });
});
