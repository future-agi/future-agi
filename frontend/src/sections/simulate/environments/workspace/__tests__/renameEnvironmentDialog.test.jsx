import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";

const useRenameEnvironment = vi.fn();
vi.mock("src/api/simulate-environments/environments", () => ({
  useRenameEnvironment: (...args) => useRenameEnvironment(...args),
}));

const { default: RenameEnvironmentDialog } = await import(
  "../RenameEnvironmentDialog"
);

const env = { id: "env-1", name: "Support" };

describe("RenameEnvironmentDialog", () => {
  beforeEach(() => useRenameEnvironment.mockReset());

  it("submits the rename on Enter", async () => {
    const mutate = vi.fn();
    useRenameEnvironment.mockReturnValue({ mutate, isPending: false });
    render(<RenameEnvironmentDialog open env={env} onClose={vi.fn()} />);

    const field = screen.getByLabelText(/Environment name/);
    await userEvent.clear(field);
    await userEvent.type(field, "Renamed{Enter}");

    await waitFor(() => expect(mutate).toHaveBeenCalledTimes(1));
    expect(mutate.mock.calls[0][0]).toMatchObject({
      id: "env-1",
      name: "Renamed",
    });
  });

  it("does not double-submit on Enter while a rename is already in flight", async () => {
    const mutate = vi.fn();
    useRenameEnvironment.mockReturnValue({ mutate, isPending: true });
    render(<RenameEnvironmentDialog open env={env} onClose={vi.fn()} />);

    const field = screen.getByLabelText(/Environment name/);
    await act(async () => {
      fireEvent.submit(field.closest("form"));
      fireEvent.submit(field.closest("form"));
    });

    expect(mutate).not.toHaveBeenCalled();
  });

  it("says why the server refused the name", async () => {
    const mutate = vi.fn((_, { onError }) =>
      onError({
        detail: "Another environment has this name.",
        statusCode: 400,
      }),
    );
    useRenameEnvironment.mockReturnValue({ mutate, isPending: false });
    render(<RenameEnvironmentDialog open env={env} onClose={vi.fn()} />);

    await userEvent.type(screen.getByLabelText(/Environment name/), "{Enter}");

    expect(
      await screen.findByText("Another environment has this name."),
    ).toBeVisible();
  });

  it("closes from Escape, a click outside and Cancel", async () => {
    useRenameEnvironment.mockReturnValue({ mutate: vi.fn(), isPending: false });
    const onClose = vi.fn();
    render(<RenameEnvironmentDialog open env={env} onClose={onClose} />);

    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);
    await userEvent.click(document.querySelector(".MuiDialog-container"));
    expect(onClose).toHaveBeenCalledTimes(2);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(3);
  });

  it("stays open while the rename is saving", async () => {
    useRenameEnvironment.mockReturnValue({ mutate: vi.fn(), isPending: true });
    const onClose = vi.fn();
    render(<RenameEnvironmentDialog open env={env} onClose={onClose} />);

    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await userEvent.click(document.querySelector(".MuiDialog-container"));
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(onClose).not.toHaveBeenCalled();
  });
});
