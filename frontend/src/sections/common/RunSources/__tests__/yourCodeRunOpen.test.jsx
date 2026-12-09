import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import NameCellWithActions from "src/sections/develop-detail/ExperimentTab/RowHoverActions";

vi.mock("src/sections/develop-detail/ExperimentTab/RunRowMenu", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/ExperimentTab/LeaderboardCells", () => ({
  IterationNameCell: () => null,
}));

const datasetId = "d0000000-0000-4000-8000-000000000101";
const experimentId = "e0000000-0000-4000-8000-000000000102";
const runId = "a0000000-0000-4000-8000-000000000103";

function renderUploadedRun(experiment) {
  // The dataset runs catalog deliberately returns null for a standalone run.
  const data = {
    dataset_id: datasetId,
    run_id: runId,
    experiment_id: experiment,
    experiment_name: experiment ? "Support agent" : null,
    task_kind: "external",
    status: "completed",
    label: "#12",
    metadata: { runner: "run_and_upload.py" },
    success_rate: { passed: 2, total: 2 },
  };
  render(
    <ThemeProvider theme={createTheme()}>
      <MemoryRouter>
        <NameCellWithActions node={{}} data={data} context={{ datasetId }} />
      </MemoryRouter>
    </ThemeProvider>,
  );
}

afterEach(cleanup);

describe("Open on an uploaded Your code run", () => {
  it("opens the experiment identified by the catalog row at this run", () => {
    renderUploadedRun(experimentId);
    expect(screen.getByRole("link", { name: /open/i })).toHaveAttribute(
      "href",
      `/dashboard/develop/experiment/${experimentId}/data?datasetId=${datasetId}&run=${runId}`,
    );
  });

  it("does not link a completed standalone run to a null experiment", () => {
    renderUploadedRun(null);
    expect(
      screen.queryByRole("link", { name: /open/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Open" }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("No linked experiment")).toBeInTheDocument();
  });
});
