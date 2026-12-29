import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import TrendCard from "../TrendCard";
import { buildSegments, runTops } from "../insightsDistribution";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const theme = createTheme({ palette: palette("light"), typography });

const top = (id, name, count, total) => ({
  category_id: id,
  name,
  count,
  share: count / total,
  status: "active",
});

// Two runs sorted into the saved categories (the second found nothing of
// "Forgot password"), then one that found its categories afresh.
const runs = [
  {
    id: "run-3",
    status: "completed",
    taxonomy_mode: "discover",
    created_at: "2026-10-28T06:17:00Z",
    finished_at: "2026-10-28T06:19:00Z",
    analysed_count: 9,
    distribution: [
      top("c", "Agent reports success after a tool call failed", 5, 9),
      top("d", "Agent repeats the same advice", 4, 9),
    ],
  },
  {
    id: "run-2",
    status: "completed",
    taxonomy_mode: "classify",
    created_at: "2026-10-28T06:08:00Z",
    finished_at: "2026-10-28T06:09:00Z",
    analysed_count: 12,
    distribution: [
      top("a", "Tool failure reported as success", 12, 12),
      top("b", "Forgot password loops", 0, 12),
    ],
  },
  {
    id: "run-1",
    status: "completed",
    taxonomy_mode: "discover",
    created_at: "2026-10-28T05:28:00Z",
    finished_at: "2026-10-28T05:31:00Z",
    analysed_count: 12,
    distribution: [
      top("a", "Tool failure reported as success", 9, 12),
      top("b", "Forgot password loops", 3, 12),
    ],
  },
];

const renderCard = (runId, list = runs) =>
  render(
    <ThemeProvider theme={theme}>
      <TrendCard
        runs={list}
        runId={runId}
        order={["a", "b", "c", "d"]}
        onSelectRun={() => {}}
        onCategory={() => {}}
      />
    </ThemeProvider>,
  );

const legend = (runId) => {
  render(
    <ThemeProvider theme={theme}>
      <TrendCard
        runs={runs}
        runId={runId}
        order={["a", "b", "c", "d"]}
        onSelectRun={() => {}}
        onCategory={() => {}}
      />
    </ThemeProvider>,
  );
  return within(screen.getByRole("list"))
    .getAllByRole("listitem")
    .map((item) => item.textContent);
};

describe("TrendCard legend", () => {
  it("doesn't read a rediscovered run's earlier categories as 0%", () => {
    expect(legend("run-3")).toEqual([
      "Agent reports success after a tool call failed56%",
      "Agent repeats the same advice44%",
      "Tool failure reported as successnot in this run",
      "Forgot password loopsnot in this run",
    ]);
  });

  it("keeps 0% for a category the run sorted into and found nothing of", () => {
    expect(legend("run-2")).toEqual([
      "Tool failure reported as success100%",
      "Forgot password loops0%",
      "Agent reports success after a tool call failednot in this run",
      "Agent repeats the same advicenot in this run",
    ]);
  });

  it("offers only this run's categories to open", () => {
    legend("run-3");
    expect(
      screen.getByRole("button", { name: "Agent repeats the same advice" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Forgot password loops" }),
    ).toBeNull();
  });
});

describe("TrendCard legend past the eight categories the trend names", () => {
  // Two runs of ten categories (20 down to 11) and 10 that matched none, of
  // 165 each: Topics 9 and 10 (12 and 11) are past the eighth slot.
  const tenRun = (id, createdAt) => ({
    id,
    status: "completed",
    taxonomy_mode: "classify",
    created_at: createdAt,
    finished_at: createdAt,
    analysed_count: 165,
    distribution: [
      ...Array.from({ length: 10 }, (_, i) =>
        top(`c${i + 1}`, `Topic ${i + 1}`, 20 - i, 165),
      ),
      {
        category_id: "u",
        name: "Other",
        count: 10,
        share: 10 / 165,
        status: "unmatched",
      },
    ],
  });
  const twoRuns = [
    tenRun("run-b", "2026-12-13T05:31:00Z"),
    tenRun("run-a", "2026-12-12T05:31:00Z"),
  ];
  const order = Array.from({ length: 10 }, (_, i) => `c${i + 1}`);
  const entries = ({ hub }) => {
    const card = (
      <TrendCard
        runs={twoRuns}
        runId="run-b"
        order={order}
        onSelectRun={() => {}}
        onCategory={() => {}}
      />
    );
    render(
      <ThemeProvider theme={theme}>
        {hub ? (
          <InsightsHubContext.Provider
            value={{ inHub: true, projectId: "p1", setProject: () => {} }}
          >
            {card}
          </InsightsHubContext.Provider>
        ) : (
          card
        )}
      </ThemeProvider>,
    );
    return within(screen.getByRole("list"))
      .getAllByRole("listitem")
      .map((item) => item.textContent);
  };

  it("keeps the categories it doesn't name apart from Other in the hub", () => {
    const shown = entries({ hub: true });
    expect(shown).toHaveLength(10);
    // Topics 1 to 8, 20 down to 13 of 165, largest first.
    expect(shown.slice(0, 8)).toEqual([
      "Topic 112%",
      "Topic 212%",
      "Topic 311%",
      "Topic 410%",
      "Topic 510%",
      "Topic 69%",
      "Topic 78%",
      "Topic 88%",
    ]);
    // 23 of 165 the trend doesn't name, then the 10 that matched nothing.
    expect(shown.slice(-2)).toEqual(["More categories14%", "Other6%"]);
    expect(screen.getByRole("button", { name: "Topic 8" })).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "More categories" }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "Other" })).toBeNull();
  });

  it("still folds them into Other outside the hub", () => {
    const shown = entries({ hub: false });
    expect(shown).toHaveLength(9);
    expect(shown.at(-1)).toBe("Other20%");
    expect(shown.join(" ")).not.toContain("More categories");
  });
});

describe("TrendCard chart", () => {
  it("breaks the chart where a run found its categories afresh", () => {
    const { container } = renderCard("run-3");
    const breaks = container.querySelectorAll("[data-break]");
    expect([...breaks].map((line) => line.dataset.break)).toEqual(["run-3"]);
    expect(breaks[0]).toHaveAttribute("stroke-dasharray", "4 3");
    expect(
      screen.getByText("Categories were found afresh at the dashed line"),
    ).toBeInTheDocument();
  });

  it("labels runs minutes apart without overlapping, the open one kept", () => {
    const close = runs.map((run) =>
      run.id === "run-2"
        ? {
            ...run,
            created_at: "2026-10-28T06:18:00Z",
            finished_at: "2026-10-28T06:18:30Z",
          }
        : run,
    );
    const { container } = renderCard("run-2", close);
    const labels = [...container.querySelectorAll("svg text")]
      .filter((text) => !text.textContent.endsWith("%"))
      .map((text) => text.textContent);
    // 6:18 and 6:19 sit a few pixels apart: only the open run's is shown.
    expect(labels).toHaveLength(2);
    expect(labels[1]).toBe(
      new Date("2026-10-28T06:18:30Z").toLocaleTimeString("en-US", {
        hour: "numeric",
        minute: "2-digit",
      }),
    );
  });
});

describe("TrendCard with one completed run", () => {
  const single = (list, runDetail = null) =>
    render(
      <ThemeProvider theme={theme}>
        <TrendCard
          runs={list}
          run={runDetail}
          runId="run-1"
          order={["a", "b"]}
          currentSegments={buildSegments(runTops(runs[2]), {
            order: ["a", "b"],
          })}
          onSelectRun={() => {}}
          onRunNow={() => {}}
        />
      </ThemeProvider>,
    );

  it("says so of a report's only run", () => {
    single([runs[2]]);
    expect(screen.getByText(/^One run so far\./)).toBeInTheDocument();
  });

  it("doesn't call it the only run beside a pager counting a stopped one", () => {
    const stopped = {
      id: "run-2",
      status: "failed",
      error_code: "stopped",
      created_at: "2026-10-28T06:08:00Z",
      finished_at: "2026-10-28T06:09:00Z",
      analysed_count: 8,
      distribution: [],
    };
    single([stopped, runs[2]], {
      ...runs[2],
      run_number: 1,
      run_count: 2,
      previous_run_id: null,
      next_run_id: "run-2",
    });
    expect(
      screen.getByText(/^Only one of the last 2 runs completed so far\./),
    ).toBeInTheDocument();
    expect(screen.queryByText(/One run so far/)).toBeNull();
    expect(screen.getByText(/Run 1 of 2/)).toBeInTheDocument();
  });

  it("lists a size-folded bar as the hub draws it: N more, then Other apart", async () => {
    // Ten categories (20 down to 11) and 10 that matched none, of 165.
    const run = {
      id: "run-9",
      status: "completed",
      taxonomy_mode: "discover",
      created_at: "2026-12-13T05:28:00Z",
      finished_at: "2026-12-13T05:31:00Z",
      analysed_count: 165,
      distribution: [
        ...Array.from({ length: 10 }, (_, i) =>
          top(`c${i + 1}`, `Topic ${i + 1}`, 20 - i, 165),
        ),
        {
          category_id: "u",
          name: "Other",
          count: 10,
          share: 10 / 165,
          status: "unmatched",
        },
      ],
    };
    const order = Array.from({ length: 10 }, (_, i) => `c${i + 1}`);
    render(
      <ThemeProvider theme={theme}>
        <TrendCard
          runs={[run]}
          runId={run.id}
          order={order}
          currentSegments={buildSegments(runTops(run), {
            order,
            foldBySize: true,
          })}
          onSelectRun={() => {}}
          onCategory={() => {}}
        />
      </ThemeProvider>,
    );
    const entries = within(screen.getByRole("list"))
      .getAllByRole("listitem")
      .map((item) => item.textContent);
    expect(entries).toHaveLength(10);
    // Topics 9 and 10 (12 and 11) are the 2 more; Other is only the 10.
    expect(entries.slice(-2)).toEqual(["2 more14%", "Other6%"]);
    expect(screen.getByRole("img")).toHaveAttribute(
      "aria-label",
      expect.stringMatching(/, 2 more 14%, Other 6%$/),
    );
    // A named category opens; Other doesn't. "2 more" says which two it
    // holds, and opens into them, each one opening too.
    expect(screen.getByRole("button", { name: "Topic 8" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Other" })).toBeNull();
    const more = screen.getByRole("button", { name: "2 more" });
    fireEvent.mouseOver(more);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /Topic 9 · 7%\s*Topic 10 · 7%/,
    );
    fireEvent.click(more);
    expect(screen.getByRole("button", { name: "Topic 9" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Topic 10" }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show fewer" }));
    expect(screen.queryByRole("button", { name: "Topic 9" })).toBeNull();
  });

  it("doesn't call a run with no categories one that didn't complete", () => {
    // Completed, but its lens left every unit out: no failures found.
    const empty = {
      id: "run-2",
      status: "completed",
      taxonomy_mode: "classify",
      created_at: "2026-10-28T06:08:00Z",
      finished_at: "2026-10-28T06:09:00Z",
      analysed_count: 0,
      distribution: [],
    };
    single([empty, runs[2]], {
      ...runs[2],
      run_number: 1,
      run_count: 2,
      previous_run_id: null,
      next_run_id: "run-2",
    });
    expect(
      screen.getByText(/^Only one run has categories so far\./),
    ).toBeInTheDocument();
    expect(screen.queryByText(/completed so far/)).toBeNull();
    expect(screen.getByText(/Run 1 of 2/)).toBeInTheDocument();
  });
});


describe("TrendCard pager beyond 50 runs", () => {
  const makeRuns = (count, completedCount = count) =>
    Array.from({ length: count }, (_, i) => ({
      id: `r-${count - i}`,
      status: i < completedCount ? "completed" : "failed",
      taxonomy_mode: "classify",
      created_at: "2026-10-28T06:00:00Z",
      finished_at: "2026-10-28T06:01:00Z",
      analysed_count: i < completedCount ? 10 : 0,
      distribution: i < completedCount ? runs[2].distribution : [],
    }));

  it("shows exact server run_number and run_count for a run outside the 50-item chart list", () => {
    const onSelectRun = vi.fn();
    render(
      <ThemeProvider theme={theme}>
        <TrendCard
          runs={makeRuns(50)}
          runId="r-3"
          run={{
            id: "r-3",
            created_at: "2026-10-01T06:00:00Z",
            finished_at: "2026-10-01T06:01:00Z",
            run_number: 3,
            run_count: 55,
            previous_run_id: "r-2",
            next_run_id: "r-4",
          }}
          order={["a", "b"]}
          onSelectRun={onSelectRun}
        />
      </ThemeProvider>,
    );

    expect(screen.getByText(/Run 3 of 55/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Older" }));
    expect(onSelectRun).toHaveBeenCalledWith("r-2");
    fireEvent.click(screen.getByRole("button", { name: "Newer" }));
    expect(onSelectRun).toHaveBeenCalledWith("r-4");
  });

  it("disables Older when previous_run_id is null and keeps chart-window copy consistent", () => {
    const list = makeRuns(50, 1);
    render(
      <ThemeProvider theme={theme}>
        <TrendCard
          runs={list}
          runId="r-1"
          run={{
            id: "r-1",
            created_at: "2026-10-01T06:00:00Z",
            finished_at: "2026-10-01T06:01:00Z",
            run_number: 1,
            run_count: 55,
            previous_run_id: null,
            next_run_id: "r-2",
          }}
          order={["a", "b"]}
          currentSegments={buildSegments(runTops(runs[2]), {
            order: ["a", "b"],
          })}
          onSelectRun={() => {}}
        />
      </ThemeProvider>,
    );

    expect(
      screen.getByText(/^Only one of the last 50 runs completed so far\./),
    ).toBeInTheDocument();
    expect(screen.getByText(/Run 1 of 55/)).toBeInTheDocument();
    expect(screen.queryByText(/of 55 runs completed/)).toBeNull();
    expect(screen.getByRole("button", { name: "Older" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Newer" })).toBeEnabled();
  });

  it("keeps the pager row mounted with disabled buttons while the selected run is loading", () => {
    render(
      <ThemeProvider theme={theme}>
        <TrendCard
          runs={makeRuns(50)}
          runId="r-3"
          run={{
            id: "r-55",
            created_at: "2026-10-28T06:00:00Z",
            finished_at: "2026-10-28T06:01:00Z",
            run_number: 55,
            run_count: 55,
            previous_run_id: "r-54",
            next_run_id: null,
          }}
          order={["a", "b"]}
          onSelectRun={() => {}}
        />
      </ThemeProvider>,
    );

    expect(screen.getByRole("button", { name: "Older" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Newer" })).toBeDisabled();
    expect(screen.queryByText(/Run 55 of 55/)).toBeNull();
  });
});
