// The eval-task bridge the toolbar's `Run eval task ▾` mounts: "new" goes to
// Eval Task creation for this dataset, "attach" lists existing tasks.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get, post: vi.fn() },
  endpoints: { project: {} },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/sections/tasks/datasetSourceApi", () => ({
  EVAL_TASK_DATASET_SOURCE_URL: "/attach/",
  buildDatasetTaskCreateUrl: ({ datasetId }) =>
    `/dashboard/tasks/create?dataset=${datasetId}`,
}));

import DatasetEvalTaskBridge from "../DatasetEvalTaskBridge";

const Where = () => {
  const loc = useLocation();
  return <div data-testid="where">{`${loc.pathname}${loc.search}`}</div>;
};

const renderBridge = (intent, onClose = vi.fn()) => {
  render(
    <MemoryRouter initialEntries={["/develop/ds-1"]}>
      <Routes>
        <Route
          path="/develop/:dataset"
          element={
            <DatasetEvalTaskBridge
              datasetId="ds-1"
              intent={intent}
              onClose={onClose}
            />
          }
        />
        <Route path="*" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );
  return onClose;
};

afterEach(() => {
  cleanup();
  get.mockReset();
});

describe("DatasetEvalTaskBridge", () => {
  it('"new" opens Eval Task creation for this dataset', async () => {
    const onClose = renderBridge("new");
    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe(
        "/dashboard/tasks/create?dataset=ds-1",
      ),
    );
    expect(onClose).toHaveBeenCalled();
    expect(get).not.toHaveBeenCalled();
  });

  it('"attach" lists the existing eval tasks', async () => {
    get.mockResolvedValue({
      data: { result: { table: [{ id: "t1", name: "Tone check" }] } },
    });
    renderBridge("attach");
    expect(
      screen.getByText("Attach & run existing Eval Task"),
    ).toBeInTheDocument();
    expect(await screen.findByText("Tone check")).toBeInTheDocument();
  });

  it('"attach" says so when there are no tasks yet', async () => {
    get.mockRejectedValue(new Error("down"));
    renderBridge("attach");
    expect(
      await screen.findByText(/No eval tasks found yet/),
    ).toBeInTheDocument();
  });
});
