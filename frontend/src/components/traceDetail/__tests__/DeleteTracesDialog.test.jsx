import React from "react";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";

// The confirm dialog behind both trace delete entry points: nothing is sent
// before the confirm, the request names the ids and their count, and only a
// delete that went through reports back to the caller.
const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  snackbar: vi.fn(),
}));

vi.mock("notistack", () => ({ enqueueSnackbar: mocks.snackbar }));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, post: mocks.post },
    endpoints: {
      ...actual.endpoints,
      project: {
        ...actual.endpoints.project,
        deleteTraces: (projectId) =>
          `/tracer/project/${projectId}/traces/delete/`,
      },
    },
  };
});

import DeleteTracesDialog from "../DeleteTracesDialog";

const renderDialog = (props) =>
  render(
    <DeleteTracesDialog
      open
      onClose={vi.fn()}
      projectId="project-1"
      traceIds={["t-1", "t-2", "t-1"]}
      {...props}
    />,
  );

describe("DeleteTracesDialog", () => {
  beforeEach(() => {
    mocks.post.mockReset();
    mocks.snackbar.mockReset();
  });

  it("deletes the distinct ids on confirm and reports back", async () => {
    mocks.post.mockResolvedValue({ data: { deleted_count: 2, failed: [] } });
    const onDeleted = vi.fn();
    renderDialog({ onDeleted });

    expect(mocks.post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Delete 2 traces" }));

    await waitFor(() => expect(onDeleted).toHaveBeenCalledTimes(1));
    expect(mocks.post).toHaveBeenCalledWith(
      "/tracer/project/project-1/traces/delete/",
      { trace_ids: ["t-1", "t-2"], confirm_count: 2 },
    );
    expect(mocks.snackbar).toHaveBeenCalledWith("2 traces deleted", {
      variant: "success",
    });
  });

  it("keeps the selection on a refusal and shows the reason", async () => {
    mocks.post.mockRejectedValue({ detail: "Viewers can't delete traces." });
    const onDeleted = vi.fn();
    renderDialog({ onDeleted, traceIds: ["t-1"] });

    fireEvent.click(screen.getByRole("button", { name: "Delete trace" }));

    await waitFor(() =>
      expect(mocks.snackbar).toHaveBeenCalledWith(
        "Viewers can't delete traces.",
        { variant: "error" },
      ),
    );
    expect(onDeleted).not.toHaveBeenCalled();
  });
});
