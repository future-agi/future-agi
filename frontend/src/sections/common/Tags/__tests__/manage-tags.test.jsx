import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import ManageTagsDialog from "../ManageTagsDialog";

const update = vi.hoisted(() => ({ mutateAsync: vi.fn() }));

vi.mock("../useTags", () => ({
  tagErrorText: (e) => String(e),
  useTags: () => ({
    data: {
      tags: [{ id: "t1", name: "candidate", color: "blue", used_on: {} }],
    },
    isLoading: false,
  }),
  useUpdateTag: () => update,
  useDeleteTag: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

const renderNameField = () => {
  render(<ManageTagsDialog open onClose={vi.fn()} />);
  return screen.getByRole("textbox", { name: "Name of candidate" });
};

describe("Manage tags name field", () => {
  beforeEach(() => {
    update.mutateAsync.mockReset();
    update.mutateAsync.mockResolvedValue({});
  });

  it("saves the typed name once on Enter", async () => {
    const user = userEvent.setup();
    const input = renderNameField();

    await user.clear(input);
    await user.type(input, "golden{Enter}");

    expect(update.mutateAsync).toHaveBeenCalledTimes(1);
    expect(update.mutateAsync).toHaveBeenCalledWith({
      id: "t1",
      name: "golden",
    });
  });

  it("does not save on the Enter that ends text composition", async () => {
    const user = userEvent.setup();
    const input = renderNameField();

    await user.clear(input);
    await user.type(input, "golden");
    fireEvent.keyDown(input, { key: "Enter", isComposing: true });

    expect(update.mutateAsync).not.toHaveBeenCalled();
    expect(input).toHaveFocus();
  });
});
