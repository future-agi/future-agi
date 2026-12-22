// `Run eval task ▾ › Attach & run existing task`: the dialog that lists the
// existing eval tasks. "New eval task" navigates from the toolbar itself.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get, post: vi.fn() },
  endpoints: { project: {} },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/sections/tasks/datasetSourceApi", () => ({
  EVAL_TASK_DATASET_SOURCE_URL: "/attach/",
}));

import DatasetEvalTaskBridge from "../DatasetEvalTaskBridge";

// test-utils adds the app theme, a router and a fresh query client.
const renderBridge = () => {
  const onClose = vi.fn();
  const onCreateNew = vi.fn();
  render(
    <DatasetEvalTaskBridge
      datasetId="ds-1"
      onClose={onClose}
      onCreateNew={onCreateNew}
    />,
  );
  return { onClose, onCreateNew };
};

afterEach(() => {
  cleanup();
  get.mockReset();
});

describe("DatasetEvalTaskBridge", () => {
  it("lists the existing eval tasks", async () => {
    get.mockResolvedValue({
      data: { result: { table: [{ id: "t1", name: "Tone check" }] } },
    });
    renderBridge();
    expect(
      screen.getByText("Attach & run existing Eval Task"),
    ).toBeInTheDocument();
    expect(await screen.findByText("Tone check")).toBeInTheDocument();
    expect(get).toHaveBeenCalledTimes(1);
  });

  it("says so when there are no tasks yet", async () => {
    get.mockResolvedValue({ data: { result: { table: [] } } });
    renderBridge();
    expect(
      await screen.findByText(/No eval tasks found yet/),
    ).toBeInTheDocument();
  });

  it("shows an error with Retry when the list fails to load", async () => {
    get.mockRejectedValue(new Error("down"));
    renderBridge();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't load eval tasks.",
    );
    expect(screen.queryByText(/No eval tasks found yet/)).toBeNull();
    get.mockResolvedValue({
      data: { result: { table: [{ id: "t1", name: "Tone check" }] } },
    });
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Tone check")).toBeInTheDocument();
  });

  it("hands New Eval Task to the toolbar", async () => {
    get.mockResolvedValue({ data: { result: { table: [] } } });
    const { onClose, onCreateNew } = renderBridge();
    fireEvent.click(screen.getByRole("button", { name: "New Eval Task" }));
    await waitFor(() => expect(onCreateNew).toHaveBeenCalledTimes(1));
    expect(onClose).toHaveBeenCalled();
  });
});
