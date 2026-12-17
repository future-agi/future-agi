import React from "react";
import PropTypes from "prop-types";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import { useConfirmRemoval } from "./useConfirmRemoval";

function Harness({ action }) {
  const [requestRemoval, confirmation] = useConfirmRemoval("Save and activate");
  return (
    <>
      <button
        type="button"
        onClick={() => requestRemoval("Llama Guard", action)}
      >
        Open
      </button>
      {confirmation}
    </>
  );
}

Harness.propTypes = { action: PropTypes.func.isRequired };

describe("draft removal confirm", () => {
  it("names the thing, states one consequence and names the verb on the red button", async () => {
    const action = vi.fn();
    render(<Harness action={action} />);
    await userEvent.click(screen.getByRole("button", { name: "Open" }));
    const dialog = screen.getByRole("dialog", { name: "Remove Llama Guard?" });
    expect(dialog).toHaveAccessibleDescription(
      "Click Save and activate to apply the removal.",
    );
    expect(within(dialog).queryByText(/from the draft\?/)).toBeNull();
    expect(within(dialog).getByRole("button", { name: "Close" })).toBeVisible();
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveClass(
      "MuiButton-outlined",
    );
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Remove from draft" }),
    );
    expect(action).toHaveBeenCalledTimes(1);
  });
});
