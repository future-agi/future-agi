import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Link, MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

vi.mock("src/sections/develop/realBackendCaps", () => ({
  datasetCaps: () => ({ pendingChanges: true }),
}));
vi.mock("src/api/develop/dataset-versions", () => ({
  latestOf: () => ({ id: "v1", number: 4 }),
  useDatasetVersions: () => ({ data: [{ id: "v1", number: 4 }] }),
}));
vi.mock("../../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("../SaveVersionDialog", () => ({ default: () => null }));
vi.mock("../../DataGrid/newRowsReveal", () => ({ followSavedRows: vi.fn() }));

import PendingChangesGate from "../PendingChangesGate";
import { useChangeSetStore } from "../changeSetStore";
import { useVersionDialogs } from "../versionDialogsStore";

const theme = createTheme({ palette: palette("light") });
const stage = () =>
  act(() => {
    useChangeSetStore
      .getState()
      .addOp("d1", { op: "add_row", temp_id: "new-0", cells: {} });
  });
const clearStaged = () => act(() => useChangeSetStore.getState().discard("d1"));

const mount = () =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={["/d/d1"]}>
        <Link to="/other">go-other</Link>
        <Link to="/d/d1?tab=experiments">same-page</Link>
        <Routes>
          <Route
            path="/d/:dataset"
            element={
              <>
                <div>dataset-page</div>
                <PendingChangesGate />
              </>
            }
          />
          <Route path="/other" element={<div>other-page</div>} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );

const unload = () => {
  const ev = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(ev);
  return ev;
};

beforeEach(() => {
  useChangeSetStore.setState({ sets: {} });
  useVersionDialogs.setState({ save: null, gate: null });
});
afterEach(cleanup);

describe("leaving a dataset with staged edits", () => {
  it("asks the browser to confirm a reload or tab close while edits are staged", () => {
    mount();
    stage();
    const ev = unload();
    expect(ev.defaultPrevented).toBe(true);
    expect(ev.returnValue).not.toBeUndefined();
  });

  it("does not ask the browser when nothing is staged", () => {
    mount();
    const ev = unload();
    expect(ev.defaultPrevented).toBe(false);
  });

  it("stops asking the browser after the edits are saved", () => {
    mount();
    stage();
    act(() => useVersionDialogs.getState().openSave("d1"));
    // saving clears the staged edits
    clearStaged();
    expect(unload().defaultPrevented).toBe(false);
  });

  it("stops asking the browser after the edits are discarded", () => {
    mount();
    stage();
    clearStaged();
    expect(unload().defaultPrevented).toBe(false);
  });

  it("shows the app dialog on in-app navigation and holds the page until confirmed", async () => {
    const user = userEvent.setup();
    mount();
    stage();
    await user.click(screen.getByText("go-other"));
    expect(await screen.findByRole("dialog")).toBeTruthy();
    expect(screen.getByText("dataset-page")).toBeTruthy();
    expect(screen.queryByText("other-page")).toBeNull();
    await user.click(screen.getByRole("button", { name: /leave/i }));
    await waitFor(() => expect(screen.getByText("other-page")).toBeTruthy());
    expect(useChangeSetStore.getState().getOps("d1")).toHaveLength(0);
  });

  it("keeps the page and the edits when the dialog is cancelled", async () => {
    const user = userEvent.setup();
    mount();
    stage();
    await user.click(screen.getByText("go-other"));
    await screen.findByRole("dialog");
    await user.click(screen.getByRole("button", { name: /stay/i }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByText("dataset-page")).toBeTruthy();
    expect(screen.queryByText("other-page")).toBeNull();
    expect(useChangeSetStore.getState().getOps("d1")).toHaveLength(1);
  });

  it("asks nothing on in-app navigation when nothing is staged", async () => {
    const user = userEvent.setup();
    mount();
    await user.click(screen.getByText("go-other"));
    expect(await screen.findByText("other-page")).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("does not ask when only the tab inside the same dataset page changes", async () => {
    const user = userEvent.setup();
    mount();
    stage();
    await user.click(screen.getByText("same-page"));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByText("dataset-page")).toBeTruthy();
  });
});
