import { describe, it, expect, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import Share from "../Share";

describe("Share", () => {
  it("does not present the confirmation button as a primary save action", () => {
    const onClose = vi.fn();
    render(<Share open body="Share this link." onClose={onClose} />);

    const confirmButton = screen.getByLabelText("close-share-project");
    expect(confirmButton).toHaveTextContent("Close");
    expect(confirmButton).not.toHaveClass("MuiButton-contained");
    expect(confirmButton).toHaveClass("MuiButton-outlined");
    expect(
      screen.queryByLabelText("finish-share-project"),
    ).not.toBeInTheDocument();
  });

  it("says the copied link still requires workspace access", () => {
    render(<Share open body="Share this link." onClose={vi.fn()} />);

    expect(
      screen.getByText(
        "This copies the page link. Only people with access to this workspace can open it.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/without access control/i),
    ).not.toBeInTheDocument();
  });

  it("offers a single close action instead of duplicate Cancel and Close buttons", () => {
    render(<Share open body="Share this link." onClose={vi.fn()} />);

    expect(
      screen.queryByLabelText("Cancel-share-project"),
    ).not.toBeInTheDocument();
    expect(screen.getAllByLabelText(/-share-project$/)).toHaveLength(1);
  });

  it("still just closes the dialog when the confirmation button is clicked", async () => {
    const onClose = vi.fn();
    render(<Share open body="Share this link." onClose={onClose} />);

    await userEvent.click(screen.getByLabelText("close-share-project"));

    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
