import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

vi.mock("src/sections/common/Runs/RunChip", () => ({
  default: ({ run }) => <span>{run.label}</span>,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  PERMISSIONS: { UPDATE: "update" },
  RolePermission: { DATASETS: { update: { Owner: true } } },
}));
vi.mock("src/api/develop/r2", () => ({
  useRunConfigs: () => ({
    data: {
      results: [
        {
          run_id: "r3",
          label: "#3",
          name: "Upload",
          kind: "prompt",
          config: { kind: "prompt" },
        },
      ],
    },
  }),
}));
vi.mock("src/api/develop/runs", () => ({
  useExperimentDetail: () => ({ data: null }),
}));
vi.mock("../../iterate/iterateModel", () => ({ canIterate: () => true }));

import { BoardRunCards } from "../cells/ExampleCells";
import ScoreMatrix from "../drawer/ScoreMatrix";
import IterateFromHereButton from "../../iterate/IterateFromHereButton";

const latency = { key: "eval:lat", name: "latency_ms", output_type: "score" };
const run = { run_id: "r3", label: "#3", name: "Upload" };
const row = {
  example_id: "e0",
  row_order: 0,
  results: { r3: { status: "done", scores: { "eval:lat": { value: 640 } } } },
};

describe("one leaderboard run in the drawer and on phone cards", () => {
  it("reads a latency eval in seconds on a phone card", () => {
    render(
      <BoardRunCards
        rows={[row]}
        runId="r3"
        context={{ runsById: { r3: run } }}
        onOpenRow={() => {}}
        metrics={[latency]}
      />,
    );
    expect(screen.getByText("0.64 s")).toBeInTheDocument();
    expect(screen.queryByText(/640\s?ms/)).toBeNull();
  });

  it("names each score as the grid header does, never by its raw key", () => {
    const correctness = {
      key: "eval:ac",
      name: "answer_correctness",
      output_type: "score",
    };
    render(
      <BoardRunCards
        rows={[
          {
            ...row,
            results: {
              r3: {
                status: "done",
                scores: { "eval:lat": { value: 640 }, "eval:ac": { value: 1 } },
              },
            },
          },
        ]}
        runId="r3"
        context={{ runsById: { r3: run } }}
        onOpenRow={() => {}}
        metrics={[correctness, latency]}
      />,
    );
    expect(screen.getByText("Answer correctness")).toBeInTheDocument();
    expect(screen.getByText("Latency")).toBeInTheDocument();
    expect(screen.queryByText("answer_correctness")).toBeNull();
    expect(screen.queryByText("latency_ms")).toBeNull();
  });

  it("names the Scores column as this run, not the run index", () => {
    render(
      <ScoreMatrix
        metrics={[latency]}
        runs={[run]}
        colors={{}}
        row={row}
        onPick={() => {}}
        boardEntry
      />,
    );
    expect(screen.queryByText("#3")).toBeNull();
    expect(screen.getByText("This run")).toBeInTheDocument();
    expect(screen.queryByText("This entry")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "latency_ms This run" }),
    ).toBeInTheDocument();
    expect(screen.getByText("0.64 s")).toBeInTheDocument();
  });

  it("keeps the run chip and the usual time outside a leaderboard run", () => {
    render(
      <ScoreMatrix
        metrics={[latency]}
        runs={[run]}
        colors={{}}
        row={row}
        onPick={() => {}}
      />,
    );
    expect(screen.getByText("#3")).toBeInTheDocument();
    expect(screen.queryByText("This run")).toBeNull();
    expect(screen.queryByText("0.64 s")).toBeNull();
  });

  it("offers Test a fix without the run index", () => {
    render(
      <MemoryRouter>
        <IterateFromHereButton runId="r3" rowId="e0" boardEntry />
      </MemoryRouter>,
    );
    const button = screen.getByTestId("iterate-from-here");
    expect(button).toHaveTextContent("Test a fix on this run from here");
    expect(button).not.toHaveTextContent("#3");
  });

  it("keeps the run index on Test a fix outside a leaderboard run", () => {
    render(
      <MemoryRouter>
        <IterateFromHereButton runId="r3" rowId="e0" />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("iterate-from-here")).toHaveTextContent("#3");
  });
});
