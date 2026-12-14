import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const { default: StopAnswerDialog } = await import("../StopAnswerDialog");

const renderDialog = (props = {}) => {
  const onCancel = vi.fn();
  const onConfirm = vi.fn();
  const utils = render(
    <StopAnswerDialog
      open
      answering
      onCancel={onCancel}
      onConfirm={onConfirm}
      {...props}
    />,
  );
  return { ...utils, onCancel, onConfirm };
};

describe("StopAnswerDialog", () => {
  it("says the answers so far are kept and offers Keep going and Stop", () => {
    renderDialog();
    expect(screen.getByText("Stop answering?")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Trials already answered are kept, and those being answered now still finish. Trials not started yet are left unread.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Keep going" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Stop" })).toBeInTheDocument();
  });

  it("stops on Stop and keeps going on Keep going", async () => {
    const user = userEvent.setup();
    const { onCancel, onConfirm } = renderDialog();
    await user.click(screen.getByRole("button", { name: "Keep going" }));
    expect(onCancel).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "Stop" }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("closes itself when answering ends while it is open", async () => {
    const { rerender, onCancel, onConfirm } = renderDialog();
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    rerender(
      <StopAnswerDialog
        open
        answering={false}
        onCancel={onCancel}
        onConfirm={onConfirm}
      />,
    );

    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    // Closing itself is not the person's choice: neither action ran.
    expect(onCancel).not.toHaveBeenCalled();
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("holds Stop while the stop is on its way", () => {
    renderDialog({ stopping: true });
    expect(screen.getByRole("button", { name: "Stopping…" })).toBeDisabled();
  });
});
