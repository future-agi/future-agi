import React from "react";
import { fireEvent, render, renderHook, screen } from "src/utils/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { NotesPanel } from "../DockPanels";
import useWorkspaceActions from "../useWorkspaceActions";

const { mutate } = vi.hoisted(() => ({ mutate: vi.fn() }));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()), useNavigate: () => vi.fn(),
}));
vi.mock("src/api/develop/r3", () => ({
  useTaskReviewMutation: () => ({ mutate, isPending: false }),
}));
vi.mock("src/sections/common/ux/useShortcuts", () => ({
  default: () => {}, openShortcutSheet: vi.fn(),
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: () => {},
}));
vi.mock("src/sections/common/ux/toast", () => ({ default: vi.fn() }));
vi.mock("src/sections/common/ux/CopyButton", () => ({
  default: () => null, copyText: vi.fn(),
}));

const verdict = (author, mine, choice) => ({ author, mine, choice });
const note = (id, author, mine, canDelete) => ({
  id, author, mine, can_delete: canDelete, text: `note ${id}`,
  at: "2026-01-01T00:00:00Z",
});

function actions(review, me) {
  return renderHook(() => useWorkspaceActions({
    datasetId: "dataset",
    st: { params: {}, set: vi.fn(), rail: "all" },
    d: {
      rowId: "row", row: { label: "Task" }, review,
      lanes: [{ id: "a", label: "A" }, { id: "b", label: "B" }],
      laneIds: ["a", "b"], selection: ["a", "b"], marks: {},
    },
    focusIdx: 1, setFocusIdx: vi.fn(), ui: { me },
  }));
}

describe("server review capabilities", () => {
  beforeEach(() => mutate.mockReset());

  it("does not claim another reviewer's verdict with the same display name", () => {
    const mine = verdict("Same name", true, "left");
    const peer = verdict("Same name", false, "right");
    const { result } = actions({ verdicts: [mine, peer] }, "Same name");
    expect(result.current.current).toEqual(mine);
    result.current.reason("My reason");
    expect(mutate.mock.calls[0][0]).toEqual({
      datasetId: "dataset", row_id: "row", run_ids: ["a", "b"],
      verdict: { reason: "My reason" },
    });
    const onlyPeer = actions({ verdicts: [peer] }, "Same name");
    expect(onlyPeer.result.current.current).toBeNull();
  });

  it("retains the current verdict after the author is renamed", () => {
    const historical = verdict("Old name", true, "tie");
    const { result } = actions({ verdicts: [historical] }, "New name");
    expect(result.current.current).toEqual(historical);
  });

  it("shows delete only for permitted notes, not equal or historical names", () => {
    const onDelete = vi.fn();
    const own = note("mine", "Old name", true, true);
    render(<NotesPanel
      notes={[own, note("peer", "New name", false, false),
        note("viewer", "New name", true, false)]}
      me="New name" onAdd={vi.fn()} onDelete={onDelete}
      laneLabelOf={() => "A"} busy={false}
    />);
    const buttons = screen.getAllByRole("button", { name: "Delete note" });
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0]);
    expect(onDelete).toHaveBeenCalledWith(own);
  });
});
