import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ConfirmDialog from "../ConfirmDialog";

const TITLE = "Delete the Golden dataset?";

function renderDialog(props = {}) {
  const onConfirm = vi.fn();
  const onClose = vi.fn();
  render(
    <ConfirmDialog
      open
      title={TITLE}
      body="Its 120 rows are deleted."
      onConfirm={onConfirm}
      onClose={onClose}
      {...props}
    />,
  );
  return { onConfirm, onClose };
}

describe("ConfirmDialog and the Enter key", () => {
  it("does not confirm on Enter when there is no name to type", () => {
    const { onConfirm, onClose } = renderDialog();
    const dialog = screen.getByRole("dialog", { name: TITLE });

    fireEvent.keyDown(dialog, { key: "Enter" });

    expect(onConfirm).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("confirms on Enter once the typed name matches", () => {
    const { onConfirm } = renderDialog({ typedConfirm: "Golden" });
    const input = screen.getByRole("textbox", {
      name: "Type Golden to confirm",
    });

    fireEvent.change(input, { target: { value: "Gold" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onConfirm).not.toHaveBeenCalled();

    fireEvent.change(input, { target: { value: "Golden" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });
});

describe("ConfirmDialog shares one destructive look", () => {
  it("says the action can't be undone when it is irreversible", () => {
    renderDialog({ irreversible: true });
    const dialog = screen.getByRole("dialog", { name: TITLE });
    expect(dialog).toHaveTextContent("Its 120 rows are deleted.");
    expect(dialog).toHaveTextContent("This can't be undone.");
  });

  it("leaves the irreversibility line out by default", () => {
    renderDialog();
    expect(screen.getByRole("dialog", { name: TITLE })).not.toHaveTextContent(
      "This can't be undone.",
    );
  });

  it("closes from the X beside the title without confirming", () => {
    const { onConfirm, onClose } = renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Close dialog" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("draws no ripple inside Keep or the confirm, so focus shows only the ring", () => {
    renderDialog({ cancelLabel: "Keep editing", confirmLabel: "Discard" });
    const keep = screen.getByRole("button", { name: "Keep editing" });
    const confirm = screen.getByRole("button", { name: "Discard" });
    expect(keep).toHaveClass("MuiButton-outlined");
    expect(confirm).toHaveClass("MuiButton-contained");
    [keep, confirm].forEach((button) => {
      fireEvent.mouseDown(button);
      fireEvent.mouseUp(button);
      expect(button.querySelector(".MuiTouchRipple-root")).toBeNull();
    });
  });
});
