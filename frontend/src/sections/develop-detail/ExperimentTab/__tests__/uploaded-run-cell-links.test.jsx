// The Errors and Trials cells link to the run's errored / flaky rows inside
// its experiment. An uploaded run without an experiment keeps the figure as
// plain text instead of a link to /experiment/null.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import { ErrorsCell, TrialsCell } from "../LeaderboardCells";

afterEach(cleanup);

const base = {
  run_id: "r1",
  label: "#1A",
  name: "SDK upload",
  status: "Completed",
  trials: 3,
  progress: { errors: 2 },
  metrics: { error_count: 2, flaky: 1 },
};
const context = { datasetId: "ds-1" };

describe("Errors cell of an uploaded run", () => {
  it("shows the count as text when experiment_id is null", () => {
    render(
      <ErrorsCell
        node={{}}
        data={{ ...base, experiment_id: null }}
        context={context}
      />,
    );
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByText("2")).toBeVisible();
    expect(document.body.innerHTML).not.toContain("/experiment/null");
  });

  it("links to the errored rows of a real experiment", () => {
    render(
      <ErrorsCell
        node={{}}
        data={{ ...base, experiment_id: "exp-1" }}
        context={context}
      />,
    );
    expect(screen.getByRole("link").getAttribute("href")).toContain(
      "/experiment/exp-1/",
    );
  });
});

describe("Trials cell of an uploaded run", () => {
  it("shows the flaky count as text when experiment_id is null", () => {
    render(
      <TrialsCell
        node={{}}
        data={{ ...base, experiment_id: null }}
        context={context}
      />,
    );
    expect(screen.queryByRole("link")).toBeNull();
    expect(document.body.innerHTML).not.toContain("/experiment/null");
  });

  it("links to the flaky rows of a real experiment", () => {
    render(
      <TrialsCell
        node={{}}
        data={{ ...base, experiment_id: "exp-1" }}
        context={context}
      />,
    );
    expect(screen.getByRole("link").getAttribute("href")).toContain(
      "/experiment/exp-1/",
    );
  });
});
