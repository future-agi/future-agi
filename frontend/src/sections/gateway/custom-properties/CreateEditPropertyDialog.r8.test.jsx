import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import CreateEditPropertyDialog from "./CreateEditPropertyDialog";

function renderDialog(props = {}) {
  const onSubmit = vi.fn();
  const onClose = vi.fn();
  render(
    <CreateEditPropertyDialog
      open
      onClose={onClose}
      onSubmit={onSubmit}
      {...props}
    />,
  );
  return { onSubmit, onClose };
}

describe("Add property dialog validation and close", () => {
  it("shows no error on an untouched form", () => {
    renderDialog();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText(/Enter a name/)).toBeNull();
    expect(screen.getByLabelText(/^Name/)).not.toHaveAttribute(
      "aria-invalid",
      "true",
    );
  });

  it("shows the name error under the field after the field is left empty", async () => {
    renderDialog();
    const name = screen.getByLabelText(/^Name/);
    await userEvent.click(name);
    await userEvent.tab();
    expect(name).toHaveAttribute("aria-invalid", "true");
    expect(name).toHaveAccessibleDescription(/Enter a name/);
  });

  it("validates on Create and does not submit an empty name", async () => {
    const { onSubmit } = renderDialog();
    await userEvent.click(screen.getByRole("button", { name: "Create" }));
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByLabelText(/^Name/)).toHaveAccessibleDescription(
      /Enter a name/,
    );
  });

  it("has an X that closes the dialog", async () => {
    const { onClose } = renderDialog();
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
  });
});
