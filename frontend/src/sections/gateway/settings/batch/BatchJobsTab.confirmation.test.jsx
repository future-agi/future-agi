import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  render,
  fireEvent,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import BatchJobsTab from "./BatchJobsTab";

const batch = vi.hoisted(() => ({ cancel: vi.fn(), status: "processing" }));
const batchId = "batch-ux330-confirm";
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("../hooks/useBatchJobs", () => ({
  useSubmitBatch: () => ({
    mutate: (_args, { onSuccess }) =>
      onSuccess({ batch_id: "batch-ux330-confirm" }),
    isPending: false,
  }),
  useBatchStatus: () => ({
    data: { status: batch.status, total: 1, summary: {} },
    isLoading: false,
  }),
  useCancelBatch: () => ({ mutate: batch.cancel, isPending: false }),
}));

async function renderTrackedJob() {
  const user = userEvent.setup();
  render(<BatchJobsTab config={{ batch: {} }} gatewayId="gateway-1" />);
  await user.click(screen.getByRole("button", { name: "Submit batch job" }));
  await user.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
  return user;
}

// Cancel sits in the row's one actions menu; the helper opens it and
// returns the menu item.
const cancelTrigger = () => {
  fireEvent.click(
    within(screen.getByRole("table")).getByRole("button", {
      name: "Actions for this batch job",
    }),
  );
  return screen.getByRole("menuitem", { name: "Cancel job" });
};

beforeEach(() => {
  batch.cancel.mockClear();
  batch.status = "processing";
});

describe("GWUX-02 batch cancellation confirmation", () => {
  it.each(["confirm", "dismiss", "Escape", "backdrop"])(
    "keeps the target text stable throughout %s exit",
    async (action) => {
      const user = await renderTrackedJob();
      await user.click(cancelTrigger());
      const dialog = screen.getByRole("dialog", {
        name: "Cancel batch job?",
      });
      if (action === "Escape") {
        fireEvent.keyDown(dialog, { key: "Escape", code: "Escape" });
      } else if (action === "backdrop") {
        fireEvent.mouseDown(dialog.parentElement);
        fireEvent.click(dialog.parentElement);
      } else {
        fireEvent.click(
          within(dialog).getByRole("button", {
            name: action === "confirm" ? "Cancel job" : "Cancel",
          }),
        );
      }
      // Inspect synchronously: the real MUI Fade still owns the closing DOM.
      expect(dialog).toBeInTheDocument();
      expect(dialog).toHaveAccessibleName("Cancel batch job?");
      expect(dialog).toHaveTextContent(
        "Queued requests are cancelled and requests in progress are asked to stop, but requests already sent may still finish and incur charges.",
      );
      expect(dialog).not.toHaveTextContent(/null|undefined/);
      if (action === "confirm") {
        expect(batch.cancel).toHaveBeenCalledTimes(1);
        expect(batch.cancel).toHaveBeenCalledWith({
          gatewayId: "gateway-1",
          batchId,
        });
      } else {
        expect(batch.cancel).not.toHaveBeenCalled();
      }
      await waitFor(() => expect(dialog).not.toBeInTheDocument());
    },
  );

  it.each(["pending", "processing"])(
    "confirms before cancelling a %s job",
    async (status) => {
      batch.status = status;
      const user = await renderTrackedJob();
      await user.click(cancelTrigger());
      expect(batch.cancel).not.toHaveBeenCalled();
      const dialog = screen.getByRole("dialog", {
        name: "Cancel batch job?",
      });
      expect(dialog).toHaveTextContent(
        "Queued requests are cancelled and requests in progress are asked to stop, but requests already sent may still finish and incur charges.",
      );
      const confirm = within(dialog).getByRole("button", {
        name: "Cancel job",
      });
      expect(confirm).toHaveClass("MuiButton-containedError");
      expect(
        within(dialog).getByRole("button", { name: "Cancel" }),
      ).toBeInTheDocument();
      await user.click(confirm);
      expect(batch.cancel).toHaveBeenCalledTimes(1);
      expect(batch.cancel).toHaveBeenCalledWith({
        gatewayId: "gateway-1",
        batchId,
      });
      await waitFor(() =>
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
      );
    },
  );

  it("Cancel dismisses without cancelling and a fresh attempt still asks", async () => {
    const user = await renderTrackedJob();
    await user.click(cancelTrigger());
    expect(batch.cancel).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(batch.cancel).not.toHaveBeenCalled();
    await user.click(cancelTrigger());
    expect(screen.getByRole("dialog")).toHaveTextContent("Cancel batch job?");
    expect(batch.cancel).not.toHaveBeenCalled();
  });

  it("Escape dismisses without cancelling", async () => {
    const user = await renderTrackedJob();
    await user.click(cancelTrigger());
    expect(batch.cancel).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(batch.cancel).not.toHaveBeenCalled();
  });
});
