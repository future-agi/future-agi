// The Test a fix panel shares its pages' keys: one Esc is one step, and on
// Side by side `I` is that page's Inspect panel.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, renderHook } from "src/utils/test-utils";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";
import useWorkspaceActions from "src/sections/task-compare/useWorkspaceActions";
import { useIterateStore } from "../iterateStore";
import IterateDock from "../IterateDock";

const h = vi.hoisted(() => ({ navigate: vi.fn() }));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => h.navigate,
}));
vi.mock("src/api/develop/r2", async (importOriginal) => ({
  ...(await importOriginal()),
  useIterate: () => ({ mutate: () => {}, isPending: false }),
}));
vi.mock("src/api/develop/r3", async (importOriginal) => ({
  ...(await importOriginal()),
  useTaskReviewMutation: () => ({ mutate: () => {} }),
}));
vi.mock("../useIterateDock", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => ({ ready: false, tabs: [], runs: [], draft: {}, changes: [] }),
}));
vi.mock("../usePublishGate", () => ({ default: () => ({}) }));

const first = useIterateStore.getState();
// Not opened: the dock draws nothing here, and its keys are bound.
const mountDock = () =>
  render(<IterateDock datasetId="d1" runIds={["a", "b"]} baselineId="a" />);
const mountSideBySide = () =>
  renderHook(() =>
    useWorkspaceActions({
      datasetId: "d1",
      st: { params: {}, set: vi.fn(), rail: "all" },
      d: {
        rowId: "row",
        row: { label: "Task" },
        review: { verdicts: [] },
        lanes: [
          { id: "a", label: "A" },
          { id: "b", label: "B" },
        ],
        laneIds: ["a", "b"],
        selection: ["a", "b"],
        baselineId: "a",
      },
      focusIdx: 1,
      setFocusIdx: vi.fn(),
      ui: { me: "Me" },
    }),
  );
const esc = () => fireEvent.keyDown(document.body, { key: "Escape" });

beforeEach(() => {
  h.navigate.mockClear();
  useShortcutStore.setState({ stack: [], paletteOpen: false });
});
afterEach(() => {
  useIterateStore.setState(first, true);
});

describe("Test a fix keys", () => {
  it.each([
    ["the page listens first", [mountSideBySide, mountDock]],
    ["the panel listens first", [mountDock, mountSideBySide]],
  ])("Esc folds the panel, the next Esc leaves the page: %s", (_, mounts) => {
    mounts.forEach((mount) => mount());
    useIterateStore.setState({ expanded: true });
    esc();
    expect(useIterateStore.getState().expanded).toBe(false);
    expect(h.navigate).not.toHaveBeenCalled();
    esc();
    expect(h.navigate).toHaveBeenCalledTimes(1);
  });

  it("I opens the panel, except on Side by side", () => {
    const open = vi.fn();
    useIterateStore.setState({ open });
    mountDock();
    fireEvent.keyDown(document.body, { key: "i" });
    expect(open).toHaveBeenCalledTimes(1);
    mountSideBySide();
    fireEvent.keyDown(document.body, { key: "i" });
    expect(open).toHaveBeenCalledTimes(1);
  });
});
