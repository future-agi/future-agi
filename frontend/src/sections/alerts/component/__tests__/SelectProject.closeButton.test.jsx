import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";

import SelectProject from "../SelectProject";

// ClosableDialog draws the cross at the top right, so the dialog's title holds
// text only and the cross is the one icon button that closes it.

const h = vi.hoisted(() => ({
  projects: { data: [], isLoading: false },
}));

vi.mock("src/sections/projects/LLMTracing/common", async (importOriginal) => ({
  ...(await importOriginal()),
  useProjectList: () => h.projects,
}));

const renderDialog = () => {
  const props = {
    open: true,
    value: null,
    onChange: vi.fn(),
    onClose: vi.fn(),
    onAction: vi.fn(),
  };
  render(<SelectProject {...props} />);
  return props;
};

beforeEach(() => {
  h.projects = {
    data: [{ id: "project-1", name: "checkout-bot" }],
    isLoading: false,
  };
});

describe("Choose a project dialog close button", () => {
  it("shows one cross, outside the title", () => {
    renderDialog();

    const title = screen
      .getByText("Choose a project")
      .closest(".MuiDialogTitle-root");
    expect(title).not.toBeNull();
    expect(within(title).queryByRole("button")).toBeNull();
    expect(screen.getAllByRole("button", { name: "Close" })).toHaveLength(1);
  });

  it("offers only the cross and Cancel as buttons when there are no projects", () => {
    h.projects = { data: [], isLoading: false };
    renderDialog();

    const buttons = within(screen.getByRole("dialog")).getAllByRole("button");
    expect(buttons).toHaveLength(2);
    expect(buttons[0]).toHaveAccessibleName("Close");
    expect(buttons[1]).toHaveAccessibleName("Cancel");
  });

  it("closes and clears the chosen project from the cross", async () => {
    const user = userEvent.setup();
    const props = renderDialog();

    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(props.onClose).toHaveBeenCalledTimes(1);
    expect(props.onChange).toHaveBeenCalledWith(null);
  });
});
