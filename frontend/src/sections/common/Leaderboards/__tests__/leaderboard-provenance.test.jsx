import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import LeaderboardProvenance, {
  LEADERBOARD_DOCS_URL,
} from "../LeaderboardProvenance";
import LeaderboardTable from "../LeaderboardTable";
import LeaderboardRunDrawer from "../LeaderboardRunDrawer";

const EXPECTED_DOCS_URL =
  "https://docs.futureagi.com/docs/evaluation/guides/leaderboards";

const TIED_BOARD = {
  definition: {
    id: "lb-1",
    name: "Release board",
    sort: { column: "eval:quality", dir: "desc" },
    columns: [{ key: "eval:quality", label: "Quality" }],
  },
  datasets: [{ id: "ds-1", name: "Examples" }],
  columns: [
    {
      key: "eval:quality",
      label: "Quality",
      name: "Quality",
      kind: "eval",
      higher_is_better: true,
    },
  ],
  rows: [
    {
      rank: 1,
      run_id: "run-1",
      label: "#1",
      name: "Model A",
      dataset_id: "ds-1",
      dataset: "Examples",
      status: "completed",
      values: { "eval:quality": 0.9 },
      n: { "eval:quality": 20 },
      tags: [],
    },
    {
      rank: 1,
      run_id: "run-2",
      label: "#2",
      name: "Model B",
      dataset_id: "ds-1",
      dataset: "Examples",
      status: "completed",
      values: { "eval:quality": 0.9 },
      n: { "eval:quality": 20 },
      tags: [],
    },
    {
      rank: 3,
      run_id: "run-3",
      label: "#3",
      name: "Model C",
      dataset_id: "ds-1",
      dataset: "Examples",
      status: "completed",
      values: { "eval:quality": 0.7 },
      n: { "eval:quality": 20 },
      tags: [],
    },
  ],
  unranked: [],
  left_out: { no_value: 0, not_finished: 0 },
};

describe("OME-2818: Leaderboard provenance, docs link, and competition tie ranks", () => {
  it("points LEADERBOARD_DOCS_URL to the real evaluation leaderboards guide", () => {
    expect(LEADERBOARD_DOCS_URL).toBe(EXPECTED_DOCS_URL);
  });

  it("renders board provenance explaining eligibility, provenance, competition ties (1, 1, 3), and valid docs link", () => {
    render(
      <LeaderboardProvenance
        variant="board"
        sortColumn={TIED_BOARD.columns[0]}
      />,
    );

    const box = screen.getByTestId("leaderboard-provenance");
    expect(box).toHaveTextContent(/Completed or PartialCompleted/i);
    expect(box).toHaveTextContent(/competition rank \(1, 1, 3\)/i);
    const link = screen.getByTestId("leaderboard-provenance-docs-link");
    expect(link).toHaveAttribute("href", EXPECTED_DOCS_URL);
  });

  it("renders drawer provenance with valid docs link and displays tied competition ranks (1, 1, 3) on the board", () => {
    render(
      <>
        <LeaderboardTable
          board={TIED_BOARD}
          tagsByName={{}}
          onOpenRun={vi.fn()}
        />
        <LeaderboardRunDrawer
          board={TIED_BOARD}
          run={TIED_BOARD.rows[1]}
          tagsByName={{}}
          onClose={vi.fn()}
        />
      </>,
    );

    const drawerBox = screen.getByTestId("leaderboard-drawer-provenance");
    expect(drawerBox).toHaveTextContent(/Score provenance/i);
    expect(drawerBox).toHaveTextContent(/competition rank \(1, 1, 3\)/i);
    expect(
      screen.getByTestId("leaderboard-drawer-provenance-docs-link"),
    ).toHaveAttribute("href", EXPECTED_DOCS_URL);

    // Table rank cells show 1, 1, 3 matching the competition tie statement.
    const rows = screen.getAllByTestId("leaderboard-row");
    const ranks = rows.map((row) =>
      row.querySelector("td")?.textContent?.trim(),
    );
    expect(ranks).toEqual(["1", "1", "3"]);
  });
});
