/* eslint-disable react/prop-types */
// Nothing starts a saved experiment schedule yet, so a run's details must not
// offer one: the control would promise a next run that never comes.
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
  default: () => <div data-testid="experiment-schedule" />,
}));

import RunDetailsPopover from "../RunDetailsPopover";

const RUN = {
  run_id: "run-1",
  experiment_id: "exp-1",
  experiment_name: "Ticket triage",
  label: "#1",
  status: "Completed",
  target_type: "prompt",
  target: {},
  progress: { total: 10, done: 10, errors: 0 },
};

afterEach(cleanup);

describe("a run's details", () => {
  it("show the run's settings without a schedule control", () => {
    render(
      <RunDetailsPopover
        anchorEl={document.body}
        onClose={() => {}}
        run={RUN}
      />,
    );
    expect(screen.getByText("Run params")).toBeInTheDocument();
    expect(screen.getByTestId("run-origin")).toBeInTheDocument();
    expect(screen.queryByTestId("experiment-schedule")).toBeNull();
  });
});
