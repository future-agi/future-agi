import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import LeaderboardTable from "../LeaderboardTable";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({
  default: ({ tags }) => <span data-testid="tags">{tags.length}</span>,
}));

const columns = [
  {
    key: "eval:acc",
    name: "Accuracy",
    output_type: "pass_fail",
    higher_is_better: true,
  },
  { key: "ops:latency", name: "Latency", unit: "ms", higher_is_better: false },
];
const mk = (i, name, values, rank, extra = {}) => ({
  run_id: `r${i}`,
  label: `#${i}`,
  name,
  dataset_id: "d",
  dataset: "Alpha",
  created_at: new Date(Date.now() - 2 * 60 * 1000).toISOString(),
  tags: ["gold"],
  rank,
  values,
  n: {},
  ...extra,
});
const base = {
  definition: { id: "b", sort: { column: "eval:acc", dir: "desc" } },
  datasets: [{ id: "d", name: "Alpha" }],
  columns,
  rows: [
    mk(1, "gpt-4o · concise-v2", { "eval:acc": 0.9, "ops:latency": 800 }, 1),
    mk(2, "claude · long", { "eval:acc": 0.5, "ops:latency": 400 }, 2),
    mk(3, "llama · x", { "eval:acc": 0.4, "ops:latency": 300 }, 3),
    mk(4, "m · y", { "eval:acc": 0.3, "ops:latency": 200 }, 4),
  ],
  unranked: [],
};

beforeEach(() => {
  window.matchMedia = (query) => ({
    matches: false,
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  });
});
afterEach(() => {
  cleanup();
  // The display sort lives in the URL; start each test in ranking order.
  window.history.replaceState(null, "", "/");
});

describe("leaderboard table run identity", () => {
  it("shows model bold and prompt muted with no run number in the cell", () => {
    render(<LeaderboardTable board={base} />);
    const row = screen.getAllByTestId("leaderboard-row")[0];
    expect(
      within(row).getByRole("link", { name: "gpt-4o" }),
    ).toBeInTheDocument();
    expect(within(row).getByText("concise-v2")).toBeInTheDocument();
    expect(within(row).queryByText(/#1/)).not.toBeInTheDocument();
  });

  it("puts the run label and upload time in a tooltip", async () => {
    render(<LeaderboardTable board={base} />);
    fireEvent.mouseOver(screen.getAllByRole("link", { name: "gpt-4o" })[0]);
    expect(
      await screen.findByText("Run 1 · uploaded 2m ago"),
    ).toBeInTheDocument();
  });

  it("shows every rank as a plain number, with no medal", () => {
    render(<LeaderboardTable board={base} />);
    expect(screen.queryAllByTestId("leaderboard-medal")).toHaveLength(0);
    const rows = screen.getAllByTestId("leaderboard-row");
    [1, 2, 3, 4].forEach((rank, i) =>
      expect(
        within(rows[i]).getByLabelText(`Rank ${rank}`),
      ).toBeInTheDocument(),
    );
  });

  it("shows the Dataset column only for a board with two or more datasets", () => {
    const { rerender } = render(<LeaderboardTable board={base} />);
    expect(
      screen.queryByRole("columnheader", { name: "Dataset" }),
    ).not.toBeInTheDocument();
    rerender(
      <LeaderboardTable
        board={{
          ...base,
          datasets: [...base.datasets, { id: "e", name: "Beta" }],
        }}
      />,
    );
    expect(
      screen.getByRole("columnheader", { name: "Dataset" }),
    ).toBeInTheDocument();
  });

  it("keeps tag chips", () => {
    render(<LeaderboardTable board={base} />);
    expect(screen.getAllByTestId("tags")).toHaveLength(4);
  });
});

describe("leaderboard table headers", () => {
  it("names each metric, shows its direction and formats by what it declares", () => {
    render(<LeaderboardTable board={base} />);
    expect(screen.getByText("Accuracy")).toBeInTheDocument();
    const hints = screen
      .getAllByTestId("leaderboard-direction-hint")
      .map((h) => h.textContent);
    expect(hints).toEqual(["Higher is better", "Lower is better"]);
    const first = screen.getAllByTestId("leaderboard-row")[0];
    expect(within(first).getByText("90.0%")).toBeInTheDocument();
    expect(within(first).getByText("800 ms")).toBeInTheDocument();
  });

  it("sorts a new metric best-first and toggles the sorted one", () => {
    render(<LeaderboardTable board={base} />);
    const dir = (name) =>
      screen.getByText(name).closest("th").getAttribute("aria-sort");
    fireEvent.click(screen.getByText("Latency"));
    expect(dir("Latency")).toBe("ascending");
    fireEvent.click(screen.getByText("Accuracy"));
    expect(dir("Accuracy")).toBe("descending");
    fireEvent.click(screen.getByText("Accuracy"));
    expect(dir("Accuracy")).toBe("ascending");
  });

  it("leaves the direction out for a metric with no declared direction", () => {
    render(
      <LeaderboardTable
        board={{
          ...base,
          columns: [{ key: "x", name: "Mystery", output_type: "score" }],
        }}
      />,
    );
    expect(screen.queryByTestId("leaderboard-direction-hint")).toBeNull();
  });
});

describe("leaderboard table ranking cues", () => {
  const withN = (ns) => ({
    ...base,
    rows: base.rows.map((r, i) => ({
      ...r,
      n: { "eval:acc": ns[i], "ops:latency": 20 },
    })),
  });

  it("bolds the best value of each column by its direction", () => {
    render(<LeaderboardTable board={base} />);
    const best = [...document.querySelectorAll("[data-best='true']")];
    expect(best.map((c) => [c.dataset.col, c.textContent])).toEqual([
      ["eval:acc", "90.0%"],
      ["ops:latency", "200 ms"],
    ]);
  });

  it("marks the best value with a small marker and leaves the cell unfilled", () => {
    render(<LeaderboardTable board={base} />);
    const best = [...document.querySelectorAll("[data-best='true']")];
    expect(best).toHaveLength(2);
    best.forEach((cell) => {
      expect(
        within(cell).getByTestId("leaderboard-best-marker"),
      ).toBeInTheDocument();
      expect(["", "transparent", "rgba(0, 0, 0, 0)"]).toContain(
        getComputedStyle(cell).backgroundColor,
      );
    });
    expect(screen.getAllByTestId("leaderboard-best-marker")).toHaveLength(2);
    const [best0] = best;
    expect(
      getComputedStyle(best0.querySelector("p, span:not([role])")).fontWeight,
    ).toBe("700");
    const plain = document.querySelector(
      "td[data-col='eval:acc']:not([data-best])",
    );
    expect(getComputedStyle(plain.querySelector("p")).fontWeight).not.toBe(
      "700",
    );
  });

  it("uses the page's content width instead of stopping short of it", () => {
    render(<LeaderboardTable board={base} />);
    const frame = screen.getByTestId("leaderboard-table-frame");
    expect(getComputedStyle(frame).maxWidth).not.toMatch(/^\d+px$/);
  });

  it("draws a thin bar for scores that have a scale", () => {
    render(<LeaderboardTable board={base} />);
    expect(screen.getAllByTestId("leaderboard-bar").length).toBe(8);
  });

  it("shows a shared n once under the header and not per cell", () => {
    render(<LeaderboardTable board={withN([20, 20, 20, 20])} />);
    expect(screen.getAllByTestId("leaderboard-header-n")).toHaveLength(2);
    expect(screen.getAllByTestId("leaderboard-header-n")[0]).toHaveTextContent(
      "n = 20",
    );
    expect(screen.queryByTestId("leaderboard-cell-n")).not.toBeInTheDocument();
  });

  it("shows n per cell only where it differs from the usual n", () => {
    render(<LeaderboardTable board={withN([20, 20, 20, 5])} />);
    // accuracy has mixed n, so no shared header line for it; latency still has one
    expect(screen.getAllByTestId("leaderboard-header-n")).toHaveLength(1);
    const odd = screen.getAllByTestId("leaderboard-cell-n");
    expect(odd).toHaveLength(1);
    expect(odd[0]).toHaveTextContent("n = 5");
  });
});

describe("leaderboard table missing data", () => {
  const withGap = {
    ...base,
    unranked: [mk(9, "mini · z", { "ops:latency": 100 }, null)],
  };

  it("shows a Not scored chip instead of a dash and explains it", async () => {
    render(<LeaderboardTable board={withGap} />);
    const row = screen.getByTestId("leaderboard-row-unranked");
    const chip = within(row).getByTestId("leaderboard-no-data");
    expect(chip).toHaveTextContent("Not scored on this run");
    expect(row.querySelector("[data-col='eval:acc']")).not.toHaveTextContent(
      "—",
    );
    fireEvent.mouseOver(chip);
    expect(
      await screen.findByText(
        "This run has no Accuracy scores, so it isn't ranked by Accuracy.",
      ),
    ).toBeInTheDocument();
  });

  it("names the sorted metric in the not ranked divider", () => {
    render(<LeaderboardTable board={withGap} />);
    expect(
      screen.getByText("Not ranked · no Accuracy data (1)"),
    ).toBeInTheDocument();
  });
});

describe("leaderboard table design rules", () => {
  it("keeps body rows 40px and the sort arrow on the right of the label", () => {
    render(<LeaderboardTable board={base} />);
    const row = screen.getAllByTestId("leaderboard-row")[0];
    expect(getComputedStyle(row).height).toBe("40px");
    const header = screen.getAllByTestId("leaderboard-sort-header")[0];
    expect(getComputedStyle(header).flexDirection).toBe("row");
  });
});
