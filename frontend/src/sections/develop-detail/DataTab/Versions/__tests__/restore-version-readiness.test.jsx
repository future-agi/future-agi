import React from "react";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import RestoreVersionDialog, {
  useRestoreDialog,
} from "../RestoreVersionDialog";

const state = vi.hoisted(() => ({
  history: null,
  changes: null,
  changesByBase: {},
  enabled: [],
  mutate: vi.fn(),
}));
vi.mock("src/api/develop/dataset-versions", () => ({
  useAsOfVersion: () => state.history,
  useVersionChanges: (_dataset, _version, { against, enabled }) => {
    state.enabled.push(enabled);
    return state.changesByBase[against] ?? state.changes;
  },
  useSaveDatasetVersion: () => ({ mutate: state.mutate, isPending: false }),
}));
vi.mock("../changeSetStore", () => ({
  useChangeSet: () => ({ hasPending: false }),
}));
vi.mock("../useVersionUrl", () => ({
  default: () => ({ viewVersion: vi.fn() }),
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));

const theme = createTheme();
const data = {
  from: 4,
  to: 6,
  counts: { added: 0, modified: 3, deleted: 0, split_changes: 0 },
  status_rows: [],
};
beforeEach(() => {
  state.history = {
    latest: { id: "v6", number: 6 },
    isLoading: false,
    isFetching: false,
    isError: false,
    isSuccess: true,
  };
  state.changesByBase = {};
  state.enabled = [];
  state.mutate.mockReset();
  useRestoreDialog.getState().close();
});
afterEach(() => {
  cleanup();
  useRestoreDialog.getState().close();
});
function open() {
  const dialog = () => (
    <ThemeProvider theme={theme}>
      <RestoreVersionDialog datasetId="ds-a" />
    </ThemeProvider>
  );
  const { rerender } = render(dialog());
  act(() =>
    useRestoreDialog.getState().open({ id: "v4", number: 4, row_count: 240 }),
  );
  return () => rerender(dialog());
}

it.each([
  [
    "pending",
    {
      data: undefined,
      isPending: true,
      isLoading: true,
      isError: false,
      isSuccess: false,
    },
  ],
  [
    "failed",
    {
      data: undefined,
      isPending: false,
      isLoading: false,
      isError: true,
      isSuccess: false,
      error: new Error("Changes unavailable"),
    },
  ],
  [
    "failed with cached counts",
    {
      data,
      isPending: false,
      isLoading: false,
      isError: true,
      isSuccess: false,
      error: new Error("Changes unavailable"),
    },
  ],
  [
    "missing counts",
    {
      data: {},
      isPending: false,
      isLoading: false,
      isError: false,
      isSuccess: true,
    },
  ],
])(
  "prevents restore when the comparison is %s and still allows cancel",
  (_label, changes) => {
    state.changes = changes;
    open();
    const confirm = screen.getByRole("button", { name: "Restore as v7" });
    expect.soft(confirm).toBeDisabled();
    fireEvent.click(confirm);
    expect.soft(state.mutate).not.toHaveBeenCalled();
    const cancel = screen.getByRole("button", { name: "Cancel" });
    expect(cancel).toBeEnabled();
    fireEvent.click(cancel);
    expect(useRestoreDialog.getState().version).toBeNull();
  },
);

it("restores the selected version only after a successful comparison", () => {
  state.changes = {
    data,
    isPending: false,
    isLoading: false,
    isError: false,
    isSuccess: true,
  };
  open();
  const confirm = screen.getByRole("button", { name: "Restore as v7" });
  expect(confirm).toBeEnabled();
  fireEvent.click(confirm);
  expect(state.mutate).toHaveBeenCalledTimes(1);
  expect(state.mutate.mock.calls[0][0]).toEqual({
    restore_from: "v4",
    base_version_id: "v6",
    description: "Restored v4",
  });
});

it("waits for the latest refresh and counts for that revision before restoring", () => {
  state.history.isFetching = true;
  state.changes = { data, isSuccess: true };
  const refresh = open();
  const confirm = () => screen.getByRole("button", { name: /restore as/i });
  expect(confirm()).toBeDisabled();
  fireEvent.click(confirm());
  expect(state.mutate).not.toHaveBeenCalled();

  // The moving latest alias still has cached counts for the previous base.
  state.history = {
    ...state.history,
    isFetching: false,
    latest: { id: "v7", number: 7 },
  };
  state.changesByBase.v7 = { data: undefined, isPending: true };
  refresh();
  expect(confirm()).toBeDisabled();
  fireEvent.click(confirm());
  expect(state.mutate).not.toHaveBeenCalled();

  state.changes = { data: { ...data, to: 7 }, isSuccess: true };
  state.changesByBase.v7 = state.changes;
  refresh();
  expect(confirm()).toBeEnabled();
  fireEvent.click(confirm());
  expect(state.mutate.mock.calls[0][0]).toMatchObject({
    restore_from: "v4",
    base_version_id: "v7",
  });
});

it("keeps the selected restore cancellable while latest loads or needs a retry", () => {
  const refetch = vi.fn().mockResolvedValue({ isError: true });
  state.history = {
    latest: null,
    isLoading: true,
    isFetching: true,
    isError: false,
    refetch,
  };
  state.changes = { data: undefined, isPending: true, isLoading: false };
  const refresh = open();
  const cancel = () => screen.getByRole("button", { name: "Cancel" });
  expect(screen.getByRole("dialog")).toHaveTextContent(
    /load|fetch|check|count|wait/i,
  );
  expect(cancel()).toBeEnabled();

  state.history = {
    ...state.history,
    isLoading: false,
    isFetching: false,
    isError: true,
  };
  refresh();
  expect(screen.getByRole("dialog")).toHaveTextContent(
    /couldn.t|failed|unable|error/i,
  );
  fireEvent.click(screen.getByRole("button", { name: /retry/i }));
  expect(refetch).toHaveBeenCalledTimes(1);
  fireEvent.click(cancel());
  expect(useRestoreDialog.getState().version).toBeNull();
  expect(state.mutate).not.toHaveBeenCalled();
});

it("keeps a ready restore on screen through a background history refresh", () => {
  state.changes = {
    data,
    isPending: false,
    isLoading: false,
    isError: false,
    isSuccess: true,
  };
  const refresh = open();
  const dialog = () => screen.getByRole("dialog");
  const confirm = () => screen.getByRole("button", { name: "Restore as v7" });
  expect(dialog()).toHaveTextContent("Restore v4 as v7?");
  expect(confirm()).toBeEnabled();

  // The re-test poll (every 3 s) or a focus refetch refreshes history with
  // the latest revision already in hand.
  state.history = { ...state.history, isFetching: true };
  state.enabled = [];
  refresh();
  expect(dialog()).toHaveTextContent("Restore v4 as v7?");
  expect(dialog()).toHaveTextContent("v7 becomes the latest version");
  expect(dialog()).not.toHaveTextContent("Loading version history");
  expect(state.enabled.length).toBeGreaterThan(0);
  expect(state.enabled.every(Boolean)).toBe(true);
  // The base may still move, so the confirm waits for the refresh to settle.
  expect(confirm()).toBeDisabled();
  fireEvent.click(confirm());
  expect(state.mutate).not.toHaveBeenCalled();

  state.history = { ...state.history, isFetching: false };
  refresh();
  expect(confirm()).toBeEnabled();
  fireEvent.click(confirm());
  expect(state.mutate.mock.calls[0][0]).toMatchObject({
    restore_from: "v4",
    base_version_id: "v6",
  });
});

it("announces the history state while the restore waits on it", () => {
  state.history = {
    latest: null,
    isLoading: true,
    isFetching: true,
    isError: false,
    refetch: vi.fn(),
  };
  state.changes = { data: undefined, isPending: true };
  const refresh = open();
  const status = () => within(screen.getByRole("dialog")).getByRole("status");
  expect(status()).toHaveTextContent("Loading version history");

  state.history = {
    ...state.history,
    isLoading: false,
    isFetching: false,
    isError: true,
  };
  refresh();
  expect(status()).toHaveTextContent("Couldn't load the latest version");
});

it("keeps the counted changes on screen while the comparison refreshes", () => {
  state.changes = {
    data,
    isPending: false,
    isLoading: false,
    isError: false,
    isSuccess: true,
    isFetching: true,
  };
  const refresh = open();
  const confirm = () => screen.getByRole("button", { name: "Restore as v7" });
  // A focus refetch of the same base (staleTime 30 s): the counts stay valid.
  expect(screen.getByRole("dialog")).toHaveTextContent(
    "v7 becomes the latest version",
  );
  expect(screen.getByRole("dialog")).not.toHaveTextContent("Counting changes");
  expect(confirm()).toBeDisabled();
  fireEvent.click(confirm());
  expect(state.mutate).not.toHaveBeenCalled();

  state.changes = { ...state.changes, isFetching: false };
  refresh();
  expect(confirm()).toBeEnabled();
});
