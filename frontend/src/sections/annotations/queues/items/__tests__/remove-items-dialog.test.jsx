import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import axios from "src/utils/axios";
import RemoveItemsDialog from "../remove-items-dialog";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

const counted = (counts) =>
  axios.post.mockResolvedValue({ data: { result: counts } });

const show = (props) => {
  const onConfirm = vi.fn();
  render(
    <RemoveItemsDialog
      open
      queueId="queue-1"
      itemIds={["item-1", "item-2"]}
      onClose={vi.fn()}
      onConfirm={onConfirm}
      {...props}
    />,
  );
  return onConfirm;
};
const removeButton = () => screen.getByRole("button", { name: "Remove" });

describe("RemoveItemsDialog", () => {
  beforeEach(() => {
    axios.post.mockReset();
  });

  it("says how many answers are deleted before one can remove", async () => {
    let answer;
    axios.post.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const onConfirm = show();

    expect(screen.getByRole("status")).toHaveTextContent(
      "Counting the answers...",
    );
    expect(removeButton()).toBeDisabled();
    // It only counts: nothing is removed by asking.
    expect(axios.post).toHaveBeenCalledWith(
      "/model-hub/annotation-queues/queue-1/items/bulk-remove/",
      { item_ids: ["item-1", "item-2"], dry_run: true },
    );

    answer({
      data: { result: { removed: 2, answers_removed: 5, answers_kept: 0 } },
    });
    expect(
      await screen.findByText(
        "5 answers given in this queue are deleted with the items.",
      ),
    ).toBeVisible();
    await userEvent.click(removeButton());
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("says that answers given elsewhere stay", async () => {
    counted({ removed: 1, answers_removed: 0, answers_kept: 1 });
    show({ itemIds: ["item-1"] });

    expect(
      await screen.findByText(
        "No answers are deleted. 1 answer stays on what was answered.",
      ),
    ).toBeVisible();
    const dialog = screen.getByRole("dialog", { name: "Remove Item" });
    expect(dialog).toBeVisible();
    // A note is written on the item itself, and goes with it.
    expect(dialog).toHaveTextContent("Any notes on it are deleted too.");
  });

  it("still lets one remove when the answers could not be counted", async () => {
    axios.post.mockRejectedValue({ statusCode: 503 });
    show();

    expect(
      await screen.findByText(/^The answers could not be counted\./),
    ).toBeVisible();
    expect(removeButton()).toBeEnabled();
  });

  it("asks nothing while it is closed", () => {
    show({ open: false });

    expect(axios.post).not.toHaveBeenCalled();
  });
});
