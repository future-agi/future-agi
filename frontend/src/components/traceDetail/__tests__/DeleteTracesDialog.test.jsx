import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";

// Deleting traces from the trace drawer and the trace list: nothing is sent
// until the person confirms in a dialog that names the trace (or the count).
const { post, enqueueSnackbar } = vi.hoisted(() => ({
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { post },
}));
vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar,
}));
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  post.mockReset();
});

async function renderDialog(props = {}) {
  const { default: DeleteTracesDialog } = await import("../DeleteTracesDialog");
  const handlers = { onClose: vi.fn(), onDeleted: vi.fn() };
  render(
    <DeleteTracesDialog
      open
      projectId="project-1"
      traceIds={["trace-1"]}
      traceName="checkout flow"
      {...handlers}
      {...props}
    />,
  );
  return handlers;
}

describe("DeleteTracesDialog", () => {
  it("fires the delete call only after confirmation", async () => {
    post.mockResolvedValue({
      data: { deleted_count: 1, deleted: ["trace-1"], not_found: [] },
    });
    const { onDeleted } = await renderDialog();

    // The dialog names the trace, and nothing has been sent yet.
    expect(screen.getByRole("dialog")).toHaveTextContent("checkout flow");
    expect(post).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Delete trace" }));

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    const [url, body] = post.mock.calls[0];
    expect(url).toContain("/tracer/project/project-1/traces/delete/");
    expect(body).toEqual({ trace_ids: ["trace-1"], confirm_count: 1 });
    await waitFor(() => expect(onDeleted).toHaveBeenCalledTimes(1));
  });

  it("never sends the delete when the person cancels", async () => {
    const { onClose, onDeleted } = await renderDialog();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(onClose).toHaveBeenCalled();
    expect(post).not.toHaveBeenCalled();
    expect(onDeleted).not.toHaveBeenCalled();
  });

  it("names the count for several traces and confirms that count", async () => {
    post.mockResolvedValue({
      data: { deleted_count: 3, deleted: ["a", "b", "c"], not_found: [] },
    });
    await renderDialog({
      traceIds: ["a", "b", "c", "a"],
      traceName: undefined,
    });

    expect(screen.getByRole("dialog")).toHaveTextContent("3 traces");
    expect(post).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Delete 3 traces" }));

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[0][1]).toEqual({
      trace_ids: ["a", "b", "c"],
      confirm_count: 3,
    });
  });

  it("shows the server's reason when the delete is refused", async () => {
    const detail = "You can't delete traces in this workspace.";
    post.mockRejectedValue({ statusCode: 403, detail });
    const { onDeleted } = await renderDialog();

    fireEvent.click(screen.getByRole("button", { name: "Delete trace" }));

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        detail,
        expect.objectContaining({ variant: "error" }),
      ),
    );
    expect(onDeleted).not.toHaveBeenCalled();
  });
});
