// A leaderboard row's ⋯ menu holds Compare with another run…: it opens the
// run list beside the menu, the list the row's own button used to open.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import RunRowMenu from "../RunRowMenu";

vi.mock("../cellContext", () => ({ useCell: (props) => props }));
vi.mock("src/api/develop/runs", async (original) => ({
  ...(await original()),
  useExperimentDetail: () => ({
    data: { runs: [] },
    isFetching: false,
    isError: false,
  }),
}));
vi.mock("src/sections/common/Runs/useRunActions", () => ({
  default: () => ({}),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const run = (letter) => ({
  run_id: `r1${letter.toLowerCase()}`,
  label: `#1${letter}`,
  experiment_id: "e1",
  experiment_name: "nightly sweep",
  target_type: "prompt",
  status: "Completed",
  kind: "prompt",
  target: {
    prompt_id: "p1",
    prompt_version_name: "V4",
    model: "gpt-4o",
    model_params: { temperature: 0.3 },
  },
});

const A = run("A");
const B = run("B");

const mount = (allRuns, data = B, navigate = vi.fn()) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <MemoryRouter>
        <RunRowMenu
          node={{ group: false }}
          data={data}
          context={{
            navigate,
            canEdit: true,
            canRun: true,
            runsPerExperiment: { e1: allRuns.length },
            datasetId: "ds",
            baselineId: A.run_id,
            allRuns,
          }}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );

afterEach(() => cleanup());

describe("a run row's ⋯ menu", () => {
  const uploaded = {
    run_id: "a0000000-0000-4000-8000-000000000103",
    label: "#12",
    experiment_id: null,
    experiment_name: null,
    target_type: "external",
    task_kind: "external",
    status: "completed",
    config: { kind: "code" },
    success_rate: { passed: 4, total: 4 },
  };

  it("enables Open to the run's own page for a standalone upload", () => {
    const navigate = vi.fn();
    mount([A, uploaded], uploaded, navigate);
    fireEvent.click(screen.getByRole("button", { name: "#12 actions" }));
    const open = screen.getByRole("menuitem", { name: "Open" });
    expect(open).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(open);
    expect(navigate).toHaveBeenCalledExactlyOnceWith(
      `/dashboard/develop/ds?tab=experiments&run=${uploaded.run_id}`,
    );
    expect(navigate.mock.calls[0][0]).not.toContain("/experiment/null");
  });

  it("opens linked runs at their catalog experiment and run", () => {
    const navigate = vi.fn();
    mount([A, B], B, navigate);
    fireEvent.click(screen.getByRole("button", { name: "#1B actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Open" }));
    expect(navigate).toHaveBeenCalledExactlyOnceWith(
      "/dashboard/develop/experiment/e1/data?datasetId=ds&run=r1b",
    );
  });

  it("opens the run list from Compare with another run…", () => {
    mount([A, B]);
    fireEvent.click(screen.getByRole("button", { name: "#1B actions" }));
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Compare with another run…" }),
    );
    expect(screen.getByText("Compare #1B with…")).toBeInTheDocument();
    expect(
      screen
        .getAllByRole("menuitem")
        .some((el) => (el.textContent ?? "").startsWith("#1A")),
    ).toBe(true);
  });

  it("leaves Compare with another run… out when there is no other run", () => {
    mount([B]);
    fireEvent.click(screen.getByRole("button", { name: "#1B actions" }));
    expect(
      screen.queryByRole("menuitem", { name: "Compare with another run…" }),
    ).toBeNull();
  });
});
