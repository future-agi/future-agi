import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";

import DuplicateAlert from "../DuplicateALert";
import { useAlertStore } from "../../store/useAlertStore";

// ClosableDialog draws the cross at the top right, so the dialog's title holds
// text only and the cross is the one icon button that closes it.

const renderDialog = () => {
  const props = {
    open: true,
    onClose: vi.fn(),
    onAction: vi.fn(),
    isLoading: false,
  };
  render(<DuplicateAlert {...props} />);
  return props;
};

beforeEach(() => {
  useAlertStore.setState({ duplicateAlertName: "Error spike copy" });
});

describe("Duplicate alert dialog close button", () => {
  it("shows one cross, outside the title", () => {
    renderDialog();

    const title = screen
      .getByText("Duplicate alert")
      .closest(".MuiDialogTitle-root");
    expect(title).not.toBeNull();
    expect(within(title).queryByRole("button")).toBeNull();
    expect(screen.getAllByRole("button", { name: "Close" })).toHaveLength(1);
  });

  it("offers only the cross, Cancel and Duplicate as buttons", () => {
    renderDialog();

    const buttons = within(screen.getByRole("dialog")).getAllByRole("button");
    expect(buttons).toHaveLength(3);
    expect(buttons[0]).toHaveAccessibleName("Close");
    expect(buttons[1]).toHaveAccessibleName("Cancel");
    expect(buttons[2]).toHaveAccessibleName("Duplicate");
  });

  it("closes and clears the new alert's name from the cross", async () => {
    const user = userEvent.setup();
    const props = renderDialog();

    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(props.onClose).toHaveBeenCalledTimes(1);
    expect(props.onAction).not.toHaveBeenCalled();
    expect(useAlertStore.getState().duplicateAlertName).toBe("");
  });
});
