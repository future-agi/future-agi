import React from "react";
import { fireEvent, render } from "src/utils/test-utils";
import { describe, expect, it, vi } from "vitest";
import DrawerHeader from "../DrawerHeader";
import { TRACE_DELETE_NOTICE } from "../traceDelete";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

// The trash button is looked up by its icon: its accessible name is the
// tooltip, which is the notice when deleting is not allowed.
const deleteButton = (container) =>
  container
    .querySelector('[data-icon="solar:trash-bin-trash-linear"]')
    ?.closest("button") ?? null;

describe("trace drawer header delete", () => {
  it("offers Delete trace when the host hands over a handler", () => {
    const onDelete = vi.fn();
    const { container } = render(
      <DrawerHeader open onClose={vi.fn()} onDelete={onDelete} />,
    );

    const button = deleteButton(container);
    expect(button).not.toBeNull();
    expect(button).toHaveAttribute("aria-label", "Delete trace");
    expect(button).not.toBeDisabled();
    fireEvent.click(button);
    expect(onDelete).toHaveBeenCalledTimes(1);
  });

  it("shows it disabled, with the notice, to a role that may not delete", () => {
    const onDelete = vi.fn();
    const { container } = render(
      <DrawerHeader
        open
        onClose={vi.fn()}
        onDelete={onDelete}
        canDelete={false}
        deleteDisabledReason={TRACE_DELETE_NOTICE}
      />,
    );

    const button = deleteButton(container);
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute("aria-label", TRACE_DELETE_NOTICE);
    fireEvent.click(button);
    expect(onDelete).not.toHaveBeenCalled();
  });

  it("offers no delete without a handler", () => {
    const { container } = render(<DrawerHeader open onClose={vi.fn()} />);

    expect(deleteButton(container)).toBeNull();
  });
});
