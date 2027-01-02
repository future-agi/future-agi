import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/topics/why/modelSwitches", () => ({
  useModelSwitches: () => [],
}));
// Row menus are covered elsewhere; a viewer sees none, unless a test lets
// this member write.
const access = vi.hoisted(() => ({ write: false }));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => access.write,
}));
// Over time reads the changes marked as expected; none here (the grid's
// own tests cover them).
vi.mock("src/sections/topics/why/releaseMarkers", async (importOriginal) => ({
  ...(await importOriginal()),
  useExpectedMarks: () => [],
}));
afterEach(() => {
  access.write = false;
});

import { ExploreTiles, Results } from "../TopicViews";

const theme = createTheme({ palette: palette("light"), typography });
const measure = {
  id: "resolution_rate",
  label: "Resolution rate",
  unit: "pct",
  higher_is_better: true,
};
const lens = { id: "want", name: "What users want" };

const row = (id, name, sessions, value, previous, extra = {}) => {
  const resolved = Math.round(sessions * value);
  return {
    id,
    name,
    lens: "want",
    live: true,
    sessions,
    measure: { value, previous, delta: value - previous },
    outcomes: {
      resolved,
      partial: 0,
      escalated: 0,
      unresolved: sessions - resolved,
    },
    chips: [],
    daily: [],
    sparkline: [
      { date: "2026-11-30", value: 10 },
      { date: "2026-12-01", value: 12 },
    ],
    comparison: "Previous 7 days",
    facts: { cost: {} },
    cells: [],
    ...extra,
  };
};
const topics = [
  row("track", "Track an order", 47900, 0.86, 0.85),
  row("refund", "Refund status", 12500, 0.61, 0.92, { chips: ["got_worse"] }),
  row("cancel", "Cancel subscription", 7200, 0.29, 0.29, { chips: ["new"] }),
  row("address", "Change delivery address", 900, 0.04, 0.05, {
    chips: ["no_tool", "silent_failure", "grew"],
  }),
];

const renderTable = (model, rows = topics, view = "bars") =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter>
        <Results
          topics={rows}
          model={{
            measure,
            splits: [],
            unit_label: { many: "Sessions" },
            ...model,
          }}
          view={view}
          lens={lens}
          topicPath={(t) => `/topics/${t.id}`}
          onOpen={vi.fn()}
          handoffs={{
            live: true,
            busy: false,
            whyOn: false,
            explain: vi.fn(),
            check: vi.fn(),
          }}
        />
      </MemoryRouter>
    </ThemeProvider>,
  );
const rowOf = (name) =>
  screen.getByRole("link", { name: new RegExp(`^${name}`) });

describe("live topics table", () => {
  it("shows Topic, Sessions, the bar and the measure, with no trend column", () => {
    const { container } = renderTable({ source: "live" });
    expect(
      screen.getByRole("heading", { name: "What users want · 4 topics" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Topic")).toBeInTheDocument();
    expect(screen.getByText("Sessions")).toBeInTheDocument();
    expect(screen.getByText("Resolution rate")).toBeInTheDocument();
    expect(
      container.querySelectorAll('[data-testid="topic-trend"]'),
    ).toHaveLength(0);
    expect(within(rowOf("Track an order")).getByText("47.9k")).toBeVisible();
    expect(within(rowOf("Refund status")).getByText("12.5k")).toBeVisible();
  });

  it("shows a change chip only on a change of 5 points or more", () => {
    renderTable({ source: "live" });
    const refund = rowOf("Refund status");
    expect(within(refund).getByText("↓ 31")).toBeInTheDocument();
    // The chip says it got worse, so the "Got worse" chip is left out.
    expect(within(refund).queryByText("Got worse")).toBeNull();
    // 1 point up, 1 point down, no change: no chip.
    for (const name of [
      "Track an order",
      "Change delivery address",
      "Cancel subscription",
    ])
      expect(within(rowOf(name)).queryByText(/^[↑↓]/)).toBeNull();
  });

  it("keeps full colour only on the row that got worse", () => {
    renderTable({ source: "live" });
    expect(within(rowOf("Refund status")).getByRole("img")).not.toHaveAttribute(
      "data-tone",
    );
    for (const name of [
      "Track an order",
      "Cancel subscription",
      "Change delivery address",
    ])
      expect(within(rowOf(name)).getByRole("img")).toHaveAttribute(
        "data-tone",
        "calm",
      );
  });

  it.each(["bars", "table"])(
    "warns a filtered chip opens its saved explanation unfiltered (%s)",
    (view) => {
      const why = {
        explanation_id: "e1",
        cause: "Prompt v2.4",
        confidence: "likely",
        clickable: true,
      };
      const rows = topics.map((t) => (t.id === "refund" ? { ...t, why } : t));
      const explain = vi.fn();
      render(
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <Results
              topics={rows}
              model={{
                measure,
                splits: [],
                unit_label: { many: "Sessions" },
                source: "live",
              }}
              view={view}
              lens={lens}
              topicPath={(t) => `/topics/${t.id}`}
              onOpen={vi.fn()}
              handoffs={{
                live: true,
                busy: false,
                whyOn: true,
                filtered: true,
                explain,
                check: vi.fn(),
              }}
            />
          </MemoryRouter>
        </ThemeProvider>,
      );
      // As the design's chips say under a filter: the cause, then that the
      // explanation covers every session and the filter is not applied.
      const chip = screen.getByTestId("why-delta-link");
      expect(chip).toHaveAccessibleName(
        /See why this changed: Prompt v2\.4 · Likely\. Opens the explanation for all sessions\. Your filters are not applied there\.$/,
      );
      fireEvent.click(chip);
      expect(explain).toHaveBeenCalledWith(
        expect.objectContaining({ id: "refund" }),
      );
    },
  );

  it("names each chip the server sends, two at most", () => {
    renderTable({ source: "live" });
    const address = rowOf("Change delivery address");
    expect(within(address).getByText("No tool")).toBeInTheDocument();
    expect(within(address).getByText("Few errors")).toBeInTheDocument();
    expect(within(address).queryByText("Grew")).toBeNull();
    expect(within(rowOf("Cancel subscription")).getByText("New")).toBeVisible();
  });

  it("capitalises the project's unit in its column header", () => {
    renderTable({ source: "live", unit_label: { one: "run", many: "runs" } });
    expect(screen.getByText("Runs")).toBeInTheDocument();
    expect(screen.queryByText("runs")).toBeNull();
  });

  it("greys a topic still sorting, with a striped bar and Sorting", () => {
    renderTable({ source: "live" }, [
      ...topics,
      row("added", "Late delivery", 0, 0, 0, {
        chips: ["sorting", "from_reports"],
        sorting: { done: 10, total: 100 },
      }),
    ]);
    const added = rowOf("Late delivery");
    expect(added).toHaveAttribute("data-sorting", "true");
    expect(within(added).getByTestId("sorting-bar")).toBeInTheDocument();
    // Its count stays empty until the sorting finishes.
    expect(within(added).getByTestId("sorting-count")).toBeEmptyDOMElement();
    expect(within(added).getByText("From a report")).toBeVisible();
    expect(within(added).getByText("Sorting")).toBeVisible();
    expect(within(added).queryByRole("img")).toBeNull();
    // The heading counts it apart, as the design does.
    expect(
      screen.getByRole("heading", {
        name: "What users want · 4 topics · 1 sorting",
      }),
    ).toBeInTheDocument();
  });

  // A topic that couldn't sort read like a normal row with a count of 0 and
  // counted as a topic.
  it("mutes a topic that couldn't sort, with no count, and counts it apart", () => {
    renderTable({ source: "live" }, [
      ...topics,
      row("probe", "Price match request", 0, 0, 0, {
        chips: ["unsorted", "new"],
      }),
    ]);
    const probe = rowOf("Price match request");
    expect(probe).toHaveAttribute("data-unsorted", "true");
    expect(within(probe).getByTestId("unsorted-count")).toBeEmptyDOMElement();
    expect(within(probe).getByText("Couldn't sort")).toBeVisible();
    expect(
      screen.getByRole("heading", {
        name: "What users want · 4 topics · 1 couldn't sort",
      }),
    ).toBeInTheDocument();
  });

  it("puts the sessions with no problem under Where AI falls short", () => {
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <Results
            topics={topics}
            model={{ measure, splits: [], source: "live" }}
            view="bars"
            lens={{ id: "short", name: "Where AI falls short" }}
            topicPath={(t) => `/topics/${t.id}`}
            onOpen={vi.fn()}
            handoffs={{ live: true, busy: false, whyOn: false }}
            noProblem={{ sessions: 52000, share: 0.72 }}
          />
        </MemoryRouter>
      </ThemeProvider>,
    );
    const none = screen.getByTestId("no-problem-row");
    expect(none).toHaveTextContent("No problem · 72%");
    expect(none).toHaveTextContent("52k");
  });

  it("puts who showed no feeling under How users feel", () => {
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <Results
            topics={topics}
            model={{ measure, splits: [], source: "live" }}
            view="bars"
            lens={{ id: "feel", name: "How users feel" }}
            topicPath={(t) => `/topics/${t.id}`}
            onOpen={vi.fn()}
            handoffs={{ live: true, busy: false, whyOn: false }}
            noFeeling={{
              name: "Showed no feeling",
              tip: "Nothing to sort",
              sessions: 52000,
              share: 0.72,
            }}
          />
        </MemoryRouter>
      </ThemeProvider>,
    );
    const none = screen.getByTestId("no-feeling-row");
    expect(none).toHaveTextContent("Showed no feeling · 72%");
    expect(none).toHaveTextContent("52k");
    expect(screen.queryByTestId("no-problem-row")).toBeNull();
  });

  it("adds the No problem found row to the table, so the rows add up", () => {
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <Results
            topics={topics}
            model={{ measure, splits: [], source: "live" }}
            view="table"
            lens={{ id: "short", name: "Where AI falls short" }}
            topicPath={(t) => `/topics/${t.id}`}
            onOpen={vi.fn()}
            handoffs={{ live: true, busy: false, whyOn: false }}
            noProblem={{ sessions: 52000, share: 0.72 }}
          />
        </MemoryRouter>
      </ThemeProvider>,
    );
    const none = screen.getByTestId("no-problem-table-row");
    expect(none).toHaveTextContent("No problem found");
    expect(none).toHaveTextContent("52,000");
    expect(none).toHaveTextContent("72%");
  });

  // The first run on real sessions had two thirds of them in no topic, and
  // the list said nothing of them.
  const other = {
    id: "other",
    is_other: true,
    name: "Other",
    sessions: 95800,
    share: 0.63,
    users: 4100,
    outcomes: { resolved: 47900, partial: 0, escalated: 0, unresolved: 47900 },
    measure: { value: 0.5, previous: 0.62, delta: -0.12, significant: true },
    cost: { total_usd: 594, per_session_usd: 0.0062 },
    chips: [],
    cells: [],
  };
  const withOther = (view) =>
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <Results
            topics={topics}
            model={{ measure, splits: [], source: "live" }}
            view={view}
            lens={lens}
            topicPath={(t) => `/topics/${t.id}`}
            onOpen={vi.fn()}
            handoffs={{ live: true, busy: false, whyOn: false }}
            other={other}
            otherNote="These sessions are in none of the topics"
          />
        </MemoryRouter>
      </ThemeProvider>,
    );

  it("ends the bars with the sessions in none of the topics", async () => {
    withOther("bars");
    const last = screen.getByTestId("other-row");
    expect(last).toHaveTextContent("Other · 63%");
    expect(last).toHaveTextContent("95.8k");
    expect(last).toHaveTextContent("50%");
    // No topic: nothing to open, no change called out.
    expect(within(last).queryByRole("link")).toBeNull();
    expect(within(last).queryByText(/[↑↓]/)).toBeNull();
    // On the topics' scale: the longest bar is the biggest row's.
    expect(within(last).getByRole("img")).toHaveStyle({ width: "100%" });
    expect(within(rowOf("Track an order")).getByRole("img")).toHaveStyle({
      width: "50%",
    });
    // The key's shares are of every session drawn: 98,843 of 164,300.
    expect(
      screen.getByRole("button", { name: "What the colours mean" }),
    ).toHaveAccessibleDescription(/^Resolved 60%, Unresolved 40%$/);
    fireEvent.mouseOver(within(last).getByText("Other · 63%"));
    expect(
      await screen.findByText("These sessions are in none of the topics"),
    ).toBeInTheDocument();
  });

  it("ends the table with them too, with the same numbers", () => {
    withOther("table");
    const last = screen.getByTestId("other-table-row");
    const texts = within(last)
      .getAllByRole("cell")
      .map((td) => td.textContent);
    expect(texts.slice(0, 7)).toEqual([
      "Other",
      "95,800",
      "63%",
      "50%",
      "−12 pp",
      "4,100",
      "$0.0062",
    ]);
    expect(within(last).queryByRole("link")).toBeNull();
  });

  // A topic 21 points up on a handful of sessions had a green arrow, while
  // its explanation called it not a real change.
  it.each(["bars", "table"])(
    "draws no arrow or colour on a change the server can't tell from noise (%s)",
    (view) => {
      const small = row("write", "Write new content", 12, 0.71, 0.5);
      small.measure.significant = false;
      const real = row("refund", "Refund status", 12500, 0.61, 0.92);
      real.measure.significant = true;
      renderTable({ source: "live" }, [small, real], view);
      expect(screen.getAllByText(/[↑↓]/)).toHaveLength(1);
      expect(screen.getByText("↓ 31")).toBeVisible();
      if (view === "table") expect(screen.getByText("+21 pp")).toBeVisible();
    },
  );

  // Nothing tests a cost against chance: half as much again was painted red
  // where thousands of re-orderings of the same costs gave as much.
  const cost = {
    id: "cost_per_session",
    label: "Cost per session",
    unit: "usd",
    higher_is_better: false,
  };
  const priced = (id, name, value, previous) => {
    const found = row(id, name, 40, 0.8, 0.8);
    const delta = value - previous;
    found.measure = { value, previous, delta, q: null, significant: false };
    return found;
  };
  const costs = [
    priced("code", "Code writing", 0.15, 0.1),
    priced("explain", "Explanations", 0.05, 0.1),
  ];
  it.each(["bars", "table", "time"])(
    "shows a change of a cost in grey, with its arrow (%s)",
    async (view) => {
      renderTable({ source: "live", measure: cost }, costs, view);
      for (const text of ["↑ $0.050", "↓ $0.050"])
        expect(screen.getByText(text)).toHaveStyle({
          color: theme.palette.text.secondary,
        });
      fireEvent.mouseOver(screen.getByText("↑ $0.050"));
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        /^Up \$0\.050 from \$0\.10.*\. Not tested, so it may be chance$/,
      );
      if (view !== "time") return;
      const grid = screen.getByRole("region", { name: "Topics over time" });
      const cards = within(grid).getAllByRole("link");
      expect(cards.map((card) => card.getAttribute("data-tone"))).toEqual([
        "same",
        "same",
      ]);
      expect(within(grid).getByTestId("time-grid-header")).toHaveTextContent(
        "Changes vs the period before are not tested, so they may be chance. Faint bars are sessions a day.",
      );
    },
  );

  it("keeps the arrow of a small change of a cost, which the bars leave out", () => {
    const small = [priced("code", "Code writing", 0.104, 0.1)];
    renderTable({ source: "live", measure: cost }, small, "table");
    const change = screen.getByText("↑ $0.0040");
    expect(change).toHaveStyle({ color: theme.palette.text.secondary });
    expect(change).toHaveAttribute("title", "Not tested, so it may be chance");
  });

  it("names a row by its description and share, and its New chip's day", async () => {
    renderTable({ source: "live" }, [
      row("cancel", "Cancel subscription", 7200, 0.29, 0.29, {
        chips: ["new"],
        share: 0.07,
        description: "Wants to cancel",
        first_seen_at: "2026-11-26T08:00:00Z",
      }),
    ]);
    expect(screen.getByText("Cancel subscription")).toHaveAttribute(
      "title",
      "Wants to cancel · 7% of all Sessions",
    );
    // The name and the count show the design-system tooltip on hover, as
    // the bar's segments do.
    fireEvent.mouseOver(screen.getByTestId("topic-row-name"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Wants to cancel · 7% of all Sessions",
    );
  });

  it("shows a row's full count in the design-system tooltip", async () => {
    renderTable({ source: "live" }, [
      row("cancel", "Cancel subscription", 7200, 0.29, 0.29),
    ]);
    fireEvent.mouseOver(screen.getByTestId("topic-row-count"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "7,200 Sessions",
    );
  });

  it("draws Over time as small charts, the changed ones first", () => {
    renderTable({ source: "live" }, topics, "time");
    const grid = screen.getByRole("region", { name: "Topics over time" });
    // The design's header and key (it counted "0 got better" and had no
    // key before).
    expect(within(grid).getByTestId("time-grid-header")).toHaveTextContent(
      "1 got worse, 1 new vs the period before. Changes first. Faint bars are sessions a day.",
    );
    expect(within(grid).getByTestId("time-grid-key")).toHaveTextContent(
      "WorseBetterNewSame",
    );
    const cards = within(grid).getAllByRole("link");
    expect(cards.map((card) => card.getAttribute("data-tone"))).toEqual([
      "worse",
      "new",
      "same",
      "same",
    ]);
    expect(cards[0]).toHaveTextContent("Refund status");
  });

  it("draws each card's 14 days, its line in its card's colour", () => {
    const days = Array.from({ length: 14 }, (_, i) => ({
      date: `2026-12-${String(i + 1).padStart(2, "0")}`,
      value: 100,
    }));
    const refund = row("refund", "Refund status", 12500, 0.61, 0.92, {
      chips: ["got_worse"],
      // The time range is 7 days; the cards still draw the server's 14.
      sparkline: days.slice(-7),
      trend: days,
      measure_daily: days.map((d, i) => ({
        date: d.date,
        value: i < 9 ? 0.92 : 0.6,
      })),
    });
    renderTable({ source: "live" }, [refund], "time");
    expect(
      screen.getByRole("heading", { name: "Resolution rate · 14 days" }),
    ).toBeInTheDocument();
    const grid = screen.getByRole("region", { name: "Topics over time" });
    expect(within(grid).getByTestId("time-card-days")).toHaveTextContent(
      "Dec 1Dec 14",
    );
    expect(within(grid).getByTestId("time-card-line")).toHaveAttribute(
      "data-tone",
      "worse",
    );
    expect(within(grid).getByText("100%")).toBeInTheDocument();
  });

  it("draws and names a release only on the card the server attributes it to", () => {
    const days = Array.from({ length: 14 }, (_, i) => ({
      date: `2026-12-${String(i + 1).padStart(2, "0")}`,
      value: 100 + i,
    }));
    const daily = (drop) =>
      days.map((d, i) => ({ date: d.date, value: i < 10 ? 0.92 : drop }));
    const refund = row("refund", "Refund status", 12500, 0.61, 0.92, {
      chips: ["got_worse"],
      trend: days,
      measure_daily: daily(0.6),
      release: {
        id: "m1",
        name: "Prompt v2.4",
        at: "2026-12-11T23:59:00+00:00",
      },
    });
    const track = row("track", "Track an order", 47900, 0.86, 0.85, {
      trend: days,
      measure_daily: daily(0.86),
      release: null,
    });
    renderTable({ source: "live" }, [refund, track], "time");
    const grid = screen.getByRole("region", { name: "Topics over time" });
    const [first, second] = within(grid).getAllByRole("link");
    expect(first).toHaveTextContent("Refund status");
    expect(within(first).getByTestId("time-card-release")).toHaveTextContent(
      "Prompt v2.4 · Dec 11",
    );
    expect(
      within(first).getByTestId("time-card-release-line"),
    ).toBeInTheDocument();
    // A steady topic draws no release line and names none.
    expect(within(second).queryByTestId("time-card-release-line")).toBeNull();
    expect(within(second).queryByTestId("time-card-release")).toBeNull();

    // Hovering the release day reads it out with the measure and sessions.
    const chart = within(first).getByTestId("time-card-chart");
    chart.getBoundingClientRect = () => ({
      left: 0,
      top: 0,
      width: 140,
      height: 64,
      right: 140,
      bottom: 64,
    });
    fireEvent.mouseMove(chart, { clientX: 105 });
    const readout = screen.getByTestId("time-card-readout");
    expect(readout).toHaveTextContent("Dec 11 · Prompt v2.4");
    expect(readout).toHaveTextContent("Resolution rate 60%");
    expect(readout).toHaveTextContent("110 Sessions");
  });

  it("says who reads the ending, and what Ended badly counts", async () => {
    renderTable({
      source: "live",
      outcome_labels: { escalated: "Returned", unresolved: "Failed" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "What the colours mean" }),
    );
    expect(
      await screen.findByText(/Nobody labels them by hand/),
    ).toBeInTheDocument();
    expect(screen.getByTestId("ended-badly-meaning")).toHaveTextContent(
      "Ended badly (on Where AI falls short) = returned + failed.",
    );
  });

  // The design's table: Topic, Sessions (with a small bar), Share, the
  // measure, Change, Users, Avg cost and Trend, each header sorting it.
  it("sorts the table by a header, and back the other way", () => {
    renderTable(
      { source: "live" },
      topics.map((topic, i) => ({ ...topic, share: 0.1 * (i + 1), users: i })),
      "table",
    );
    const table = screen.getByRole("table", { name: "Topics" });
    for (const name of ["Share", "Change", "Users", "Avg cost", "Trend"])
      expect(
        within(table).getByRole("columnheader", { name }),
      ).toBeInTheDocument();
    const names = () =>
      within(table)
        .getAllByRole("row")
        .slice(1)
        .map((row) => within(row).getAllByRole("link")[0].textContent);
    fireEvent.click(within(table).getByRole("button", { name: "Sessions" }));
    expect(names()[0]).toBe("Track an order");
    fireEvent.click(within(table).getByRole("button", { name: "Sessions" }));
    expect(names()[0]).toBe("Change delivery address");
    // The measure and its change sort worst first: the lowest rate, the
    // biggest drop.
    fireEvent.click(
      within(table).getByRole("button", { name: "Resolution rate" }),
    );
    expect(names()[0]).toBe("Change delivery address");
    fireEvent.click(
      within(table).getByRole("button", { name: "Resolution rate" }),
    );
    expect(names()[0]).toBe("Track an order");
    fireEvent.click(within(table).getByRole("button", { name: "Change" }));
    expect(names()[0]).toBe("Refund status");
  });

  it("draws the measure a day and its release on a row's Trend", () => {
    // What the live read brings with the measure a day: each day's measure
    // and the release the topic is clearly worse on.
    const days = ["2026-11-29", "2026-11-30", "2026-12-01"];
    const refund = row("refund", "Refund status", 12500, 0.61, 0.92, {
      sparkline: days.map((date) => ({ date, value: 1700 })),
      measure_daily: days.map((date, i) => ({
        date,
        value: i < 2 ? 0.92 : 0.61,
      })),
      release: { id: "r1", name: "Prompt v2.4", at: "2026-11-30T23:59:00Z" },
    });
    renderTable({ source: "live" }, [refund], "table");
    const table = screen.getByRole("table", { name: "Topics" });
    const trend = within(table).getByTestId("topic-trend");
    expect(trend).toHaveAttribute("data-measure", "true");
    expect(within(table).getByTestId("topic-trend-release")).toHaveTextContent(
      "Prompt v2.4 · Nov 30",
    );
  });

  it("draws the Trend red only on a clear drop, with the outcome key", () => {
    const days = ["2026-11-29", "2026-11-30", "2026-12-01"];
    const daily = (now) =>
      days.map((date, i) => ({ date, value: i < 2 ? 0.9 : now }));
    renderTable(
      { source: "live" },
      [
        row("refund", "Refund status", 12500, 0.61, 0.92, {
          measure_daily: daily(0.61),
        }),
        row("track", "Track an order", 47900, 0.86, 0.85, {
          measure_daily: daily(0.86),
        }),
      ],
      "table",
    );
    const table = screen.getByRole("table", { name: "Topics" });
    const [refund, track] = within(table).getAllByTestId("topic-trend");
    expect(refund).toHaveAttribute("data-tone", "worse");
    expect(track).toHaveAttribute("data-tone", "quiet");
    // The table's heading carries the outcome key, as the bars' does.
    expect(
      screen.getByRole("button", { name: "What the colours mean" }),
    ).toBeInTheDocument();
  });

  // QA: on How users feel the key still led with the outcome colours and
  // Ended badly. The design fills that lens by feeling, its bars and its
  // key alike (overview.js:553-566, 1974, 2735).
  it.each(["bars", "table"])(
    "fills How users feel by feeling and defines only the feelings (%s)",
    async (view) => {
      const felt = (id, count) => ({
        lens: "feel",
        feelings: {
          satisfied: 0,
          neutral: 0,
          confused: 0,
          frustrated: 0,
          [id]: count,
        },
      });
      const feelTopics = [
        row("satisfied", "Satisfied", 750, 0.9, 0.9, felt("satisfied", 750)),
        row("frustrated", "Frustrated", 250, 0.2, 0.2, felt("frustrated", 250)),
      ];
      render(
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <Results
              topics={feelTopics}
              model={{
                measure,
                splits: [],
                source: "live",
                feelings: {
                  satisfied: 750,
                  neutral: 0,
                  confused: 0,
                  frustrated: 250,
                },
              }}
              view={view}
              lens={{ id: "feel", name: "How users feel" }}
              topicPath={(t) => `/topics/${t.id}`}
              onOpen={vi.fn()}
              handoffs={{ live: true, busy: false, whyOn: false }}
            />
          </MemoryRouter>
        </ThemeProvider>,
      );
      // Each feeling's bar is its own colour, not its outcomes.
      expect(
        screen.getByRole("img", { name: "Frustrated 100%" }),
      ).toBeInTheDocument();
      const key = screen.getByRole("button", { name: "What the colours mean" });
      expect(key).toHaveAccessibleDescription("Satisfied 75%, Frustrated 25%");
      fireEvent.click(key);
      const meaning = await screen.findByTestId("feel-legend-meaning");
      expect(meaning).toHaveTextContent(
        "When a session ends, Topics reads what the user wrote and picks one feeling from their own words alone.",
      );
      expect(meaning).toHaveTextContent(
        "Satisfied: gave thanks or praise, or said it worked.",
      );
      expect(meaning).toHaveTextContent(
        "Neutral: nothing they wrote shows a feeling.",
      );
      expect(meaning).toHaveTextContent(
        "Frustrated: complained, said it is wrong, or asked again in annoyance.",
      );
      expect(meaning).not.toHaveTextContent("Resolved");
      expect(screen.queryByTestId("ended-badly-meaning")).toBeNull();
    },
  );

  it("keeps the outcome key on How users feel when its rows carry no feelings", async () => {
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <Results
            topics={[
              row("satisfied", "Satisfied", 750, 0.9, 0.9),
              row("frustrated", "Frustrated", 250, 0.2, 0.2),
            ]}
            model={{
              measure,
              splits: [],
              source: "live",
              feelings: {
                satisfied: 750,
                neutral: 0,
                confused: 0,
                frustrated: 250,
              },
            }}
            view="bars"
            lens={{ id: "feel", name: "How users feel" }}
            topicPath={(t) => `/topics/${t.id}`}
            onOpen={vi.fn()}
            handoffs={{ live: true, busy: false, whyOn: false }}
          />
        </MemoryRouter>
      </ThemeProvider>,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "What the colours mean" }),
    );
    // The bars are drawn by outcome, so the key says what those mean.
    expect(
      await screen.findByTestId("ended-badly-meaning"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("feel-legend-meaning")).toBeNull();
  });

  it("says New where a new topic's change would be", () => {
    renderTable(
      { source: "live" },
      [
        row("cancel", "Cancel subscription", 7200, 0.29, null, {
          chips: ["new"],
          measure: { value: 0.29, previous: null, delta: null },
        }),
      ],
      "table",
    );
    const table = screen.getByRole("table", { name: "Topics" });
    const [, first] = within(table).getAllByRole("row");
    // Topic, Sessions, Share, the measure, then Change.
    const change = within(first).getAllByRole("cell")[4];
    expect(change).toHaveTextContent(/^New$/);
  });

  it("names the colours without shares, which it still reads out", async () => {
    const unclear = row("track", "Track an order", 1000, 0.5, 0.5, {
      outcomes: { resolved: 500, partial: 0, escalated: 0, unresolved: 300 },
    });
    renderTable({ source: "live" }, [unclear]);
    const key = screen.getByRole("button", { name: "What the colours mean" });
    expect(within(key).getByText("Resolved")).toBeInTheDocument();
    // 200 sessions with no outcome: Unclear is in the key.
    expect(within(key).getByText("Unclear")).toBeInTheDocument();
    expect(within(key).queryByText(/^\d+%$/)).toBeNull();
    expect(key).toHaveAccessibleDescription(/Resolved 50%.*Unclear 20%/);
    fireEvent.click(key);
    expect(await screen.findByText("Not enough to tell")).toBeInTheDocument();
    expect(screen.queryByText("The report could not tell")).toBeNull();
  });

  it("compares each version with the topic overall, oldest first", () => {
    const split = (value, v23, v24) =>
      row("refund", "Refund status", 12500, value, 0.92, {
        cells: [
          { n: 8000, value: v24 },
          { n: 4500, value: v23 },
        ],
      });
    renderTable({ source: "live", splits: ["v2.4", "v2.3"] }, [
      split(0.61, 0.92, 0.56),
    ]);
    const headers = screen
      .getAllByText(/^(All|v2\.3|v2\.4)$/)
      .map((node) => node.textContent);
    expect(headers).toEqual(["All", "v2.3", "v2.4"]);
    const refund = rowOf("Refund status");
    expect(within(refund).getByLabelText(/^v2\.3 · 92%/)).toHaveAttribute(
      "data-tone",
      "better",
    );
    expect(
      within(refund).getByLabelText(/^v2\.4 · 56% .* worse than All \(61%\)$/),
    ).toHaveAttribute("data-tone", "worse");
    expect(within(refund).getByLabelText(/^All · 61%/)).not.toHaveAttribute(
      "data-tone",
    );
    for (const name of ["Better", "Same", "Worse"])
      expect(screen.getByText(name)).toBeInTheDocument();
    expect(screen.getByText(/^Each cell is one group\./)).toBeInTheDocument();
  });

  it("fills a group level with All like the key's Same, in the project's unit", () => {
    const level = row("refund", "Refund status", 12500, 0.61, 0.92, {
      units: { one: "run", many: "runs" },
      cells: [
        { n: 8000, value: 0.618 },
        { n: 4500, value: 0.56 },
      ],
    });
    renderTable({ source: "live", splits: ["v2.4", "v2.3"] }, [level]);
    const same = within(rowOf("Refund status")).getByLabelText(
      /^v2\.4 · 62% · 8000 runs$/,
    );
    expect(same).toHaveAttribute("data-tone", "same");
    expect(same).toHaveStyle({ backgroundColor: theme.palette.divider });
  });

  it("describes no colours on a measure with no better direction", () => {
    const split = row("refund", "Refund status", 12500, 0.61, 0.92, {
      cells: [
        { n: 8000, value: 0.56 },
        { n: 4500, value: 0.92 },
      ],
    });
    renderTable(
      {
        source: "live",
        splits: ["v2.4", "v2.3"],
        measure: { ...measure, higher_is_better: null },
      },
      [split],
    );
    expect(screen.queryByText(/Red is worse/)).toBeNull();
    for (const name of ["Better", "Same", "Worse"])
      expect(screen.queryByText(name)).toBeNull();
  });

  it("marks the row whose ⋯ menu is open", () => {
    access.write = true;
    renderTable({ source: "live" });
    // Read both rows first: the open menu hides the page from role queries.
    const refund = rowOf("Refund status").parentElement;
    const track = rowOf("Track an order").parentElement;
    fireEvent.click(
      within(refund).getByRole("button", { name: "Refund status actions" }),
    );
    expect(refund).toHaveStyle({
      backgroundColor: theme.palette.action.selected,
    });
    expect(track).not.toHaveStyle({
      backgroundColor: theme.palette.action.selected,
    });
  });
});

describe("saved report view tiles", () => {
  it("draws the Table tile from the topics' sessions alone", () => {
    render(
      <ThemeProvider theme={theme}>
        <ExploreTiles
          topics={topics}
          views={[{ id: "table", label: "Table" }]}
          onView={vi.fn()}
          sectionRef={React.createRef()}
        />
      </ThemeProvider>,
    );
    const tile = screen.getByRole("button", { name: /Table/ });
    const widths = [...tile.querySelectorAll("rect")].map((rect) =>
      Number(rect.getAttribute("width")),
    );
    // One bar a topic, as long as its share of the biggest.
    expect(widths).toEqual(topics.map((t) => (210 * t.sessions) / 47900));
  });
});

describe("saved report topics table", () => {
  it("keeps its trend column, full counts and every change chip", () => {
    const report = topics.map(({ live: _live, ...t }) => ({
      ...t,
      chips: t.chips.filter((c) => c === "new"),
    }));
    const { container } = renderTable({ source: "report" }, report);
    expect(
      container.querySelectorAll('[data-testid="topic-trend"]'),
    ).toHaveLength(4);
    const track = rowOf("Track an order");
    expect(within(track).getByText("47,900")).toBeInTheDocument();
    expect(within(track).getByText("↑ 1 pp")).toBeInTheDocument();
    expect(within(track).getAllByRole("img")[0]).not.toHaveAttribute(
      "data-tone",
    );
    expect(within(rowOf("Refund status")).getByText("↓ 31 pp")).toBeVisible();
    expect(within(rowOf("Cancel subscription")).getByText("New")).toBeVisible();
  });
});
