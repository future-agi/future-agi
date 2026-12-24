/* eslint-disable react/prop-types */
// A run's details offer a schedule for an experiment that the server can run
// again. The customer's own code is theirs to start: a schedule there would
// promise a next run that never comes.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Runs/RunChip", () => ({
  default: ({ run }) => <span>{run.label}</span>,
}));
vi.mock("../RunSourceBlock", () => ({
  default: () => null,
  useRunWithConfig: (run) => ({ full: run }),
}));
vi.mock("src/sections/common/RunSettings/Schedule/ExperimentSchedule", () => ({
  default: ({ experimentId }) => (
    <div data-testid="experiment-schedule">{experimentId}</div>
  ),
}));

import RunDetailsPopover from "../RunDetailsPopover";

// As results_catalog.project_run sends a run.
const RUN = {
  run_id: "061d3901-f278-4763-8199-922b7248e132",
  experiment_id: "0a20d99c-2c03-493a-b46b-e904de42f121",
  experiment_name: "Ticket triage",
  label: "#1",
  status: "completed",
  task_kind: "prompt",
  kind: "execution",
  source: "native",
  progress: { status: "Completed", unit: "examples", total: 10, done: 10 },
};

const details = (more) =>
  render(
    <RunDetailsPopover
      anchorEl={document.body}
      onClose={() => {}}
      run={{ ...RUN, ...more }}
    />,
  );

afterEach(cleanup);

describe("a run's details", () => {
  it.each([
    ["a prompt", {}],
    ["an agent", { task_kind: "graph" }],
    ["an endpoint", { source: "http" }],
  ])("offer a schedule for the experiment of %s", (_, more) => {
    details(more);
    expect(screen.getByTestId("experiment-schedule")).toHaveTextContent(
      RUN.experiment_id,
    );
  });

  it.each([
    ["the customer's code ran", { task_kind: "external", source: "external" }],
    ["no experiment holds", { experiment_id: null }],
  ])("offer none for a run that %s", (_, more) => {
    details(more);
    expect(screen.getByText("Run params")).toBeInTheDocument();
    expect(screen.queryByTestId("experiment-schedule")).toBeNull();
  });
});
