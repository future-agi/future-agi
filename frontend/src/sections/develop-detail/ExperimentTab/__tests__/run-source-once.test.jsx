// Experiments tab: an upload run's source ("Uploaded results · SDK") shows
// once on the experiment's group row, not on every run row. A run whose
// source differs from the group's keeps its own small badge.
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import ExperimentNameCell from "../ExperimentNameCell";

vi.mock("src/sections/common/Tags/ExperimentTagChips", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/RunSources/SourceLogo", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Runs/RunsCountChip", () => ({
  default: () => null,
}));

const DATASET_ID = "7f3c0a11-0000-4000-8000-0000000000f2";

const uploadRun = (n, extra = {}) => ({
  run_id: `run-${n}`,
  dataset_id: DATASET_ID,
  experiment_id: "exp-1",
  experiment_name: "nightly",
  ordinal: n,
  label: `#${n}`,
  name: `#${n}`,
  status: "completed",
  kind: "execution",
  config: { kind: "upload" },
  ...extra,
});

const promptRun = (n) => ({
  run_id: `run-${n}`,
  dataset_id: DATASET_ID,
  experiment_id: "exp-1",
  experiment_name: "nightly",
  ordinal: n,
  label: `#${n}`,
  name: `#${n}`,
  status: "completed",
  task_kind: "prompt",
  kind: "execution",
  config: { model: { name: "gpt-4o", provider: "openai" } },
});

const context = (runs) => ({
  group: "experiment",
  datasetId: DATASET_ID,
  allRuns: runs,
  q: "",
  latestExperimentId: null,
  baselineRun: null,
  visibleByExperiment: { "exp-1": runs },
});

const renderGroup = (runs) =>
  render(
    <MemoryRouter>
      <ExperimentNameCell
        node={{ group: true, allLeafChildren: runs.map((data) => ({ data })) }}
        context={context(runs)}
      />
    </MemoryRouter>,
  );

const renderRow = (run, runs) =>
  render(
    <MemoryRouter>
      <ExperimentNameCell
        node={{ group: false }}
        data={run}
        context={context(runs)}
      />
    </MemoryRouter>,
  );

afterEach(() => cleanup());

describe("Experiments tab run source", () => {
  it("shows the shared source once on the group row", () => {
    renderGroup([uploadRun(1), uploadRun(2)]);
    expect(screen.getAllByText("Uploaded results · SDK")).toHaveLength(1);
    expect(screen.getByTestId("lb-group-source")).toBeTruthy();
  });

  it("leaves the source off a run row that matches its group", () => {
    const runs = [uploadRun(1), uploadRun(2)];
    const { container } = renderRow(runs[0], runs);
    expect(container.textContent).not.toContain("Uploaded results");
    expect(screen.queryByTestId("run-source-badge")).toBeNull();
  });

  it("badges a run whose source differs from the group's", () => {
    const runs = [uploadRun(1), promptRun(2)];
    renderRow(runs[0], runs);
    const badges = screen.getAllByTestId("run-source-badge");
    expect(badges).toHaveLength(1);
    expect(badges[0].textContent).toBe("Uploaded results · SDK");
    expect(screen.getAllByText("Uploaded results · SDK")).toHaveLength(1);
  });

  it("does not add a group source badge when the sources are mixed", () => {
    renderGroup([uploadRun(1), promptRun(2)]);
    expect(screen.queryByTestId("lb-group-source")).toBeNull();
  });
});
