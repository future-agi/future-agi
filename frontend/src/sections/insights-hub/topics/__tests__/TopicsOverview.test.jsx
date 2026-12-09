import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import configsFixture from "src/sections/projects/Insights/__tests__/fixtures/configs.json";
import runFixture from "src/sections/projects/Insights/__tests__/fixtures/run_sessions_failures_v2.json";
import { sampleText, topicsOverview } from "../topicsFromInsights";

const state = vi.hoisted(() => ({ query: null, lenses: [], sources: {} }));
vi.mock("../topicsApi", () => ({
  useTopicSources: () => ({ sources: state.sources }),
  useTopicsOverview: (projectId, lens) => {
    state.lenses.push(lens);
    return state.query;
  },
}));

import OutcomeBar from "../OutcomeBars";
import TopicsOverview from "../TopicsOverview";
import { trendValues } from "../TopicTrend";

const run = runFixture.result;
const config = configsFixture.result.configs.find(
  (c) => c.id === run.config_id,
);
const theme = createTheme({ palette: palette("light"), typography });
const HUB = "/dashboard/insights";
const FIRST = /^Unverified Claims and Fabricated Facts/;

function TopicProbe() {
  const { lens, topicId } = useParams();
  return <p>{`Topic ${lens}/${topicId}`}</p>;
}

const renderAt = (search = "") =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={[`${HUB}/p1/topics${search}`]}>
        <Routes>
          <Route
            path={`${HUB}/:observeId/topics`}
            element={<TopicsOverview />}
          />
          <Route
            path={`${HUB}/:observeId/topics/:lens/:topicId`}
            element={<TopicProbe />}
          />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );

// The stacked bar in a topic's row; the trend line, if any, comes after it.
const barOf = (name) =>
  within(screen.getByRole("link", { name })).getAllByRole("img")[0];

// A run whose changes mark the first topic new since the last report.
const freshRun = {
  ...run,
  result: {
    ...run.result,
    changes: {
      ...run.result.changes,
      categories: [{ category_id: "a55e9078defc", is_new: true }],
    },
  },
};

const billing = (stats) =>
  topicsOverview("want", config, {
    ...run,
    result: {
      totals: { count: 4 },
      categories: [{ id: "x", name: "Billing", level: 1, stats }],
    },
  });

// Every text node, space-joined, as innerText would read the page.
const pageText = (root) => {
  const parts = [];
  const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  while (walk.nextNode()) parts.push(walk.currentNode.nodeValue);
  return parts.join(" ");
};

const query = (patch) => ({
  source: null,
  overview: null,
  isLoading: false,
  isError: false,
  refetch: vi.fn(),
  ...patch,
});
const withRun = (latest) =>
  query({
    source: { config: { ...config, latest_run: latest }, run: null },
  });

beforeEach(() => {
  state.lenses = [];
  state.sources = {};
  state.query = query({
    source: { config, run },
    overview: topicsOverview("short", config, run),
  });
});

describe("TopicsOverview", () => {
  it("shows each topic with its sessions, labelled as a sample", () => {
    renderAt("?lens=short");
    expect(state.lenses).toContain("short");
    expect(
      screen.getByText("Where it falls short · 3 topics"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Unverified Claims and Fabricated Facts"),
    ).toBeInTheDocument();
    expect(screen.getByText("30")).toBeInTheDocument();
    // The column header and the legend's swatch.
    expect(screen.getAllByText("Resolved")).toHaveLength(2);
    // The date is local time (formatDay), so it comes from the same helper.
    const name = sampleText(topicsOverview("short", config, run).sample);
    expect(name).toMatch(/^From report · sample of 108 · as of /);
    expect(screen.getByRole("link", { name })).toHaveAttribute(
      "href",
      `${HUB}/p1/reports?report=${config.id}&run=${run.id}`,
    );
  });

  it("links each row to its topic page", () => {
    renderAt("?lens=short");
    expect(
      screen.getByRole("link", {
        name: /^Unverified Claims and Fabricated Facts/,
      }),
    ).toHaveAttribute(
      "href",
      `${HUB}/p1/topics/short/a55e9078defc`,
    );
  });

  it("shows each topic's share and its trend from the daily counts", () => {
    const { container } = renderAt("?lens=short");
    expect(screen.getByText("Share")).toBeInTheDocument();
    expect(screen.getByText("Trend")).toBeInTheDocument();
    const row = screen.getByRole("link", { name: FIRST });
    expect(within(row).getByText("41%")).toBeInTheDocument();
    expect(
      container.querySelectorAll('[data-testid="topic-trend"]'),
    ).toHaveLength(3);
    // No topic in this run is new.
    expect(screen.queryByText("New")).toBeNull();
  });

  it("reads each row's trend out as its daily counts, oldest first", () => {
    const topic = (id, name, daily) => ({
      id,
      name,
      level: 1,
      stats: { count: 6, daily },
    });
    state.query = query({
      source: { config, run },
      overview: topicsOverview("want", config, {
        ...run,
        result: {
          totals: { count: 12 },
          categories: [
            topic("x", "Billing", {
              "2026-10-09": 1,
              "2026-10-10": 2,
              "2026-10-11": 3,
            }),
            topic("y", "Login", {
              "2026-10-09": 3,
              "2026-10-10": 2,
              "2026-10-11": 1,
            }),
          ],
        },
      }),
    });
    renderAt("?lens=want");
    const trendOf = (name) =>
      within(screen.getByRole("link", { name })).getByRole("img", {
        name: /^Sessions a day/,
      });
    expect(trendOf(/^Billing/)).toHaveAccessibleName(
      "Sessions a day, oldest first: 1, 2, 3",
    );
    expect(trendOf(/^Login/)).toHaveAccessibleName(
      "Sessions a day, oldest first: 3, 2, 1",
    );
  });

  it("runs every trend to the last day of the report's window", () => {
    const { topics } = topicsOverview("want", config, {
      ...run,
      // Run after the window closed, so the window alone sets its last day.
      created_at: "2026-10-16T09:00:00Z",
      // An end at midnight closes Oct 15.
      scope: {
        label: "Custom",
        window: ["2026-10-09T00:00:00+00:00", "2026-10-16T00:00:00+00:00"],
      },
      result: {
        totals: { count: 5, daily: { "2026-10-09": 3, "2026-10-11": 2 } },
        categories: [
          {
            id: "x",
            name: "Billing",
            level: 1,
            stats: { count: 3, daily: { "2026-10-09": 3 } },
          },
          {
            id: "y",
            name: "Login",
            level: 1,
            stats: { count: 2, daily: { "2026-10-11": 2 } },
          },
        ],
      },
    });
    const [early, later] = topics.map((t) => trendValues(t.sparkline));
    // Both went quiet days before the window ended.
    expect(early).toEqual([3, 0, 0, 0, 0, 0, 0]);
    expect(later).toEqual([0, 0, 2, 0, 0, 0, 0]);
  });

  it("ends a report run today at today, not at the window's end", () => {
    // Today at noon in UTC-7: the window runs to the next local midnight.
    const { topics } = topicsOverview("want", config, {
      ...run,
      created_at: "2026-10-15T19:00:00Z",
      scope: {
        label: "Today",
        preset: "Today",
        window: ["2026-10-15T07:00:00+00:00", "2026-10-16T07:00:00+00:00"],
      },
      result: {
        totals: { count: 3, daily: { "2026-10-15": 3 } },
        categories: [
          {
            id: "x",
            name: "Billing",
            level: 1,
            stats: { count: 3, daily: { "2026-10-15": 3 } },
          },
        ],
      },
    });
    // One day seen so far: no drop to 0 on a day yet to come.
    expect(topics[0].sparkline).toEqual([{ date: "2026-10-15", value: 3 }]);
    expect(trendValues(topics[0].sparkline)).toEqual([3]);
  });

  it("leaves out sessions dated before a one-day report's window", () => {
    // A session's first turn can come days before the turn the report read.
    const { topics } = topicsOverview("want", config, {
      ...run,
      created_at: "2026-10-16T09:00:00Z",
      scope: {
        label: "Custom",
        window: ["2026-10-15T00:00:00+00:00", "2026-10-16T00:00:00+00:00"],
      },
      result: {
        totals: { count: 2, daily: { "2026-10-09": 1, "2026-10-15": 1 } },
        categories: [
          {
            id: "x",
            name: "Billing",
            level: 1,
            stats: { count: 1, daily: { "2026-10-15": 1 } },
          },
          {
            id: "y",
            name: "Login",
            level: 1,
            stats: { count: 1, daily: { "2026-10-09": 1 } },
          },
        ],
      },
    });
    const trendOf = (id) =>
      trendValues(topics.find((t) => t.id === id).sparkline);
    // The report's one day only, so neither draws a line.
    expect(trendOf("x")).toEqual([1]);
    expect(trendOf("y")).toEqual([0]);
  });

  it("draws no trend for a report without daily counts", () => {
    state.query = query({
      source: { config, run },
      overview: billing({ count: 4, share: 1 }),
    });
    const { container } = renderAt("?lens=want");
    expect(screen.getByText("100%")).toBeInTheDocument();
    expect(screen.queryByText("Trend")).toBeNull();
    expect(
      container.querySelectorAll('[data-testid="topic-trend"]'),
    ).toHaveLength(0);
  });

  it("fills days with no sessions and keeps the last 14 days", () => {
    expect(
      trendValues([
        { date: "2026-10-09", value: 4 },
        { date: "2026-10-12", value: 2 },
      ]),
    ).toEqual([4, 0, 0, 2]);
    const days = Array.from({ length: 20 }, (_, i) => ({
      date: `2026-10-${String(i + 1).padStart(2, "0")}`,
      value: i + 1,
    }));
    expect(trendValues(days)).toEqual(
      Array.from({ length: 14 }, (_, i) => i + 7),
    );
    expect(trendValues([{ date: "2026-10-09", value: 4 }])).toHaveLength(1);
    expect(trendValues(undefined)).toEqual([]);
    // A stray early day still gives 14 values, not every day since.
    expect(
      trendValues([
        { date: "0001-01-01", value: 1 },
        { date: "2026-10-15", value: 2 },
      ]),
    ).toEqual([...Array(13).fill(0), 2]);
  });

  it("draws every topic over the report's days, quiet days as 0", () => {
    const { topics } = topicsOverview("want", config, {
      ...run,
      result: {
        totals: {
          count: 7,
          daily: {
            "2026-10-09": 3,
            "2026-10-12": 1,
            "2026-10-13": 2,
            "2026-10-15": 1,
          },
        },
        categories: [
          {
            id: "x",
            name: "Billing",
            level: 1,
            stats: { count: 4, daily: { "2026-10-09": 3, "2026-10-12": 1 } },
          },
          {
            id: "y",
            name: "Login",
            level: 1,
            stats: { count: 2, daily: { "2026-10-13": 2 } },
          },
          {
            id: "z",
            name: "Refunds",
            level: 1,
            stats: { count: 1, daily: { "2026-10-15": 1 } },
          },
        ],
      },
    });
    const [ended, oneDay, last] = topics.map((t) => trendValues(t.sparkline));
    // Its last sessions came before the report's last day.
    expect(ended).toEqual([3, 0, 0, 1, 0, 0, 0]);
    // Seen on one day only, it still draws.
    expect(oneDay).toEqual([0, 0, 0, 0, 2, 0, 0]);
    expect(last).toEqual([0, 0, 0, 0, 0, 0, 1]);
  });

  it("marks a topic that is new since the last report", async () => {
    state.query = query({
      source: { config, run: freshRun },
      overview: topicsOverview("short", config, freshRun),
    });
    renderAt("?lens=short");
    expect(screen.getAllByText("New")).toHaveLength(1);
    const row = screen.getByRole("link", { name: FIRST });
    fireEvent.mouseOver(within(row).getByText("New"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "New since the last report",
    );
  });

  it("names the topic, the outcome and the sessions on a segment", async () => {
    renderAt("?lens=short");
    fireEvent.mouseOver(barOf(FIRST).firstChild);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Unverified Claims and Fabricated Facts · Resolved · 16 sessions (53%)",
    );
  });

  it("names the topic once on a bar with no outcomes", async () => {
    state.query = query({
      source: { config, run },
      overview: billing({ count: 4 }),
    });
    renderAt("?lens=want");
    fireEvent.mouseOver(barOf(/^Billing/).firstChild);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Billing · 4 sessions (100%)",
    );
  });

  it("opens the topic page from a segment, in place of the row link", () => {
    renderAt("?lens=short");
    // false: the segment handled the click, so the row link did not too.
    expect(fireEvent.click(barOf(FIRST).firstChild)).toBe(false);
    expect(screen.getByText("Topic short/a55e9078defc")).toBeInTheDocument();
  });

  it("leaves a modified click on a segment to the row link", () => {
    renderAt("?lens=short");
    const segment = barOf(FIRST).firstChild;
    expect(fireEvent.click(segment, { metaKey: true })).toBe(true);
    expect(screen.queryByText(/^Topic short/)).toBeNull();
  });

  it("calls onOpen from a plain segment click, outside any link", () => {
    const onOpen = vi.fn();
    const [topic] = topicsOverview("short", config, run).topics;
    render(
      <ThemeProvider theme={theme}>
        <OutcomeBar topic={topic} max={topic.sessions} onOpen={onOpen} />
      </ThemeProvider>,
    );
    const segment = screen.getByRole("img").firstChild;
    fireEvent.click(segment, { metaKey: true });
    expect(onOpen).not.toHaveBeenCalled();
    expect(fireEvent.click(segment)).toBe(false);
    expect(onOpen).toHaveBeenCalledTimes(1);
    expect(onOpen).toHaveBeenCalledWith(topic);
  });

  it("explains each colour from the legend, keeping the sample label", async () => {
    renderAt("?lens=short");
    fireEvent.click(
      screen.getByRole("button", { name: "What the colours mean" }),
    );
    expect(
      await screen.findByText("Got what they came for"),
    ).toBeInTheDocument();
    [
      "Got part of it",
      "Handed to a person",
      "Left without it, or gave up",
      "The report could not tell",
    ].forEach((line) => expect(screen.getByText(line)).toBeInTheDocument());
    expect(
      screen.getByText(/^From report · sample of 108 · as of /),
    ).toBeInTheDocument();
  });

  it("reads the colour key's shares after its name", () => {
    renderAt("?lens=short");
    expect(
      screen.getByRole("button", { name: "What the colours mean" }),
    ).toHaveAccessibleDescription(/Resolved\s*\d+%/);
  });

  it("keeps the colour key when every outcome is unclear", async () => {
    state.query = query({
      source: { config, run },
      overview: billing({ count: 4, outcomes: { unclear: 4 } }),
    });
    renderAt("?lens=want");
    const key = screen.getByRole("button", { name: "What the colours mean" });
    expect(within(key).getByText("Unclear")).toBeInTheDocument();
    expect(within(key).getByText("100%")).toBeInTheDocument();
    fireEvent.click(key);
    expect(
      await screen.findByText("The report could not tell"),
    ).toBeInTheDocument();
  });

  it("keeps to the text budget: labels and numbers, no sentences", () => {
    const { container } = renderAt("?lens=short");
    const words = pageText(container)
      .split(/\s+/)
      .filter((w) => /\w/.test(w));
    expect(words.length).toBeLessThanOrEqual(70);
    container.querySelectorAll("p, span, div, a").forEach((node) => {
      if (node.children.length) return;
      expect(node.textContent.split(/\s+/).length).toBeLessThanOrEqual(12);
    });
  });

  it("labels a report with no topics as a sample too", () => {
    state.query = query({
      source: { config, run },
      overview: { ...topicsOverview("short", config, run), topics: [] },
    });
    renderAt("?lens=short");
    expect(screen.getByText("No topics in this report")).toBeInTheDocument();
    expect(
      screen.getByText(/^From report · sample of 108/),
    ).toBeInTheDocument();
  });

  it("drops the Resolved column when no topic has outcomes", () => {
    const overview = topicsOverview("want", config, {
      ...run,
      result: {
        totals: { count: 4 },
        categories: [
          { id: "x", name: "Billing", level: 1, stats: { count: 4 } },
        ],
      },
    });
    state.query = query({ source: { config, run }, overview });
    renderAt("?lens=want");
    expect(screen.getByText("Billing")).toBeInTheDocument();
    expect(screen.queryAllByText("Resolved")).toHaveLength(0);
    expect(
      screen.queryByRole("button", { name: "What the colours mean" }),
    ).toBeNull();
  });

  it("opens the first lens with a finished report, and switches in the URL", () => {
    state.sources = { want: null, short: { config, run }, feel: null };
    renderAt();
    expect(state.lenses.at(-1)).toBe("short");
    fireEvent.click(screen.getByRole("button", { name: "How it feels" }));
    expect(state.lenses.at(-1)).toBe("feel");
  });

  it("opens the first lens when no lens has a finished report", () => {
    renderAt();
    expect(state.lenses.at(-1)).toBe("want");
  });

  it("offers one action, Run report, for a lens with no report, labelled", () => {
    state.query = query();
    renderAt("?lens=want");
    expect(screen.getByText("No report yet")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Run report" })).toHaveAttribute(
      "href",
      `${HUB}/p1/reports?new=1&lens=usage`,
    );
    expect(
      screen.getByText("From report · no sample yet"),
    ).toBeInTheDocument();
  });

  it.each([
    [
      "failed",
      { status: "failed" },
      "Last report failed",
      1,
      "From report · no sample yet",
    ],
    [
      "running",
      { status: "running", sample_size: 300 },
      "Report running",
      0,
      "From report · sample of 300 · running",
    ],
    [
      "cancelled",
      { status: "cancelled" },
      "No finished report",
      1,
      "From report · no sample yet",
    ],
  ])("says when the only report is %s", (_, latest, title, actions, label) => {
    state.query = withRun(latest);
    renderAt("?lens=short");
    expect(screen.getByText(title)).toBeInTheDocument();
    expect(
      screen.queryAllByRole("link", { name: "Run report" }),
    ).toHaveLength(actions);
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it.each([
    ["loading", () => expect(screen.queryByText(/topics$/)).toBeNull()],
    [
      "error",
      () => {
        screen.getByText("Could not load topics");
        screen.getByText("From report · no sample yet");
      },
    ],
    [
      "empty",
      () => {
        screen.getByText("No report yet");
        screen.getByText("From report · no sample yet");
      },
    ],
  ])("previews the %s state", (preview, check) => {
    renderAt(`?lens=short&state=${preview}`);
    check();
  });

  it.each([
    ["the overview", "", /^From report · sample of 108 · as of /],
    ["loading", "&state=loading", "From report · loading sample"],
    ["an error", "&state=error", "From report · no sample yet"],
    ["an empty lens", "&state=empty", "From report · no sample yet"],
  ])("shows the sample label on %s", (_, search, label) => {
    renderAt(`?lens=short${search}`);
    expect(screen.getByText(label)).toBeVisible();
  });
});
