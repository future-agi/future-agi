import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import BulkActionsBar from "../BulkActionsBar";

// The trace list's bulk "Delete N traces" action: N is the number of picked
// traces, and it is offered (disabled, with the reason) to a role that may
// not delete, to a select-all selection and to more than 1,000 traces.
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

const access = () => import("src/components/traceDetail/traceDelete");

async function renderBar({ count = 3, canDelete = true, allSelected = false }) {
  const { deleteTracesAction } = await access();
  const onAction = vi.fn();
  render(
    <BulkActionsBar
      selectedCount={count}
      onClearSelection={vi.fn()}
      onAction={onAction}
      isSimulator={false}
      actions={[deleteTracesAction({ count, canDelete, allSelected })]}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Actions" }));
  return onAction;
}

describe("bulk trace delete", () => {
  it("the bulk bar shows Delete N traces and starts the delete", async () => {
    const onAction = await renderBar({ count: 3 });

    const item = screen.getByRole("menuitem", { name: "Delete 3 traces" });
    expect(item).not.toHaveAttribute("aria-disabled");
    fireEvent.click(item);

    expect(onAction).toHaveBeenCalledWith("delete", expect.anything());
  });

  it("names a single trace in the singular", async () => {
    await renderBar({ count: 1 });

    expect(
      screen.getByRole("menuitem", { name: "Delete 1 trace" }),
    ).toBeInTheDocument();
  });

  it("a Viewer sees it disabled, with the notice", async () => {
    const { TRACE_DELETE_NOTICE, canDeleteTraces, deleteTracesAction } =
      await access();
    const onAction = await renderBar({
      count: 2,
      canDelete: canDeleteTraces("Viewer"),
    });

    const item = screen.getByRole("menuitem", { name: "Delete 2 traces" });
    expect(item).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(item);
    expect(onAction).not.toHaveBeenCalled();
    expect(
      deleteTracesAction({ count: 2, canDelete: false }).disabledReason,
    ).toBe(TRACE_DELETE_NOTICE);
  });

  it("refuses a select-all selection and more than 1,000 traces", async () => {
    const { deleteTracesAction, MAX_TRACES_PER_DELETE } = await access();

    expect(MAX_TRACES_PER_DELETE).toBe(1000);
    expect(
      deleteTracesAction({ count: 5, canDelete: true, allSelected: true })
        .disabled,
    ).toBe(true);
    expect(deleteTracesAction({ count: 1001, canDelete: true }).disabled).toBe(
      true,
    );
    expect(deleteTracesAction({ count: 1000, canDelete: true }).disabled).toBe(
      false,
    );
  });

  it("only Viewers are refused", async () => {
    const { canDeleteTraces } = await access();

    for (const role of [
      "Owner",
      "Admin",
      "Member",
      "workspace_admin",
      "workspace_member",
    ]) {
      expect(canDeleteTraces(role)).toBe(true);
    }
    for (const role of ["Viewer", "workspace_viewer", undefined]) {
      expect(canDeleteTraces(role)).toBe(false);
    }
  });
});
