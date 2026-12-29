import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import LeaderboardRunDrawer from "../LeaderboardRunDrawer";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));

const columns = [
  {
    key: "eval:acc",
    name: "Accuracy",
    output_type: "pass_fail",
    higher_is_better: true,
  },
];
const run = {
  run_id: "r1",
  name: "gpt-4o · concise-v2",
  rank: 1,
  dataset: "D",
  created_at: "2026-11-24T04:08:00Z",
  values: { "eval:acc": 0.9 },
  n: {},
};
const board = { columns, rows: [run], unranked: [] };

afterEach(cleanup);

describe("run drawer", () => {
  it("draws metric bars thicker than the 3px hairline", () => {
    render(<LeaderboardRunDrawer board={board} run={run} onClose={() => {}} />);
    const bar = screen.getByTestId("leaderboard-bar");
    expect(
      Number.parseFloat(getComputedStyle(bar).height),
    ).toBeGreaterThanOrEqual(8);
  });

  it("shows the absolute time in a tooltip on the Created value", async () => {
    render(<LeaderboardRunDrawer board={board} run={run} onClose={() => {}} />);
    const created = screen.getByTestId("leaderboard-run-created");
    fireEvent.mouseOver(created);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(/2026/);
  });
});
