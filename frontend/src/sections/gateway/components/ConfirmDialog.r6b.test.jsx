import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import ConfirmDialog from "./ConfirmDialog";

const props = () => ({
  open: true,
  onClose: vi.fn(),
  onConfirm: vi.fn(),
  title: "Delete webhook?",
  message: "Deliveries to this endpoint stop at once.",
  confirmLabel: "Delete webhook",
});

describe("ConfirmDialog destructive confirm shape", () => {
  it("offers a Close X by default that dismisses without confirming", async () => {
    const p = props();
    render(<ConfirmDialog {...p} />);
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(p.onClose).toHaveBeenCalledTimes(1);
    expect(p.onConfirm).not.toHaveBeenCalled();
  });

  it("lets a caller opt out of the Close X", () => {
    render(<ConfirmDialog {...props()} showClose={false} />);
    expect(screen.queryByRole("button", { name: "Close" })).toBeNull();
  });

  it("renders Cancel as a ghost button left of the red action", () => {
    render(<ConfirmDialog {...props()} confirmColor="error" />);
    const cancel = screen.getByRole("button", { name: "Cancel" });
    const confirm = screen.getByRole("button", { name: "Delete webhook" });
    expect(cancel).toHaveClass("MuiButton-text");
    expect(confirm).toHaveClass("MuiButton-containedError");
    // Cancel comes first in the actions row, so it sits on the left.
    expect(
      cancel.compareDocumentPosition(confirm) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("keeps the verb label on the red button while pending and shows a spinner", () => {
    render(<ConfirmDialog {...props()} isLoading />);
    const confirm = screen.getByRole("button", { name: "Delete webhook" });
    expect(confirm).toBeDisabled();
    expect(confirm).toHaveAttribute("aria-busy", "true");
    expect(within(confirm).getByRole("progressbar")).toBeInTheDocument();
    expect(screen.queryByText(/Processing/)).toBeNull();
  });

  it("uses sentence-case defaults", () => {
    render(<ConfirmDialog open onClose={vi.fn()} onConfirm={vi.fn()} />);
    expect(
      screen.getByRole("dialog", { name: "Confirm action?" }),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Confirm" })).toBeVisible();
  });
});
