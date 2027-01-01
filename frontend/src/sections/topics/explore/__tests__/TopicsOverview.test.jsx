import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
  useNavigationType,
  useParams,
} from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import configsFixture from "src/sections/projects/Insights/__tests__/fixtures/configs.json";
import runFixture from "src/sections/projects/Insights/__tests__/fixtures/run_sessions_failures_v2.json";
import { sampleText, topicsOverview } from "../topicsFromInsights";

const state = vi.hoisted(() => ({
  query: null,
  // A lens's own query, where a test gives one; state.query otherwise.
  byLens: {},
  lenses: [],
  sources: {},
  projects: { data: [] },
  // Features the deployment's license or plan denies.
  denied: new Set(),
  // The units a topic's sessions are collected as.
  rows: [],
}));
vi.mock("../topicsApi", () => ({
  useTopicSources: () => ({ sources: state.sources }),
  useTopicsOverview: (projectId, lens) => {
    state.lenses.push(lens);
    return state.byLens[lens] ?? state.query;
  },
}));
vi.mock("src/api/errorFeed/error-feed", () => ({
  useObserveProjectList: () => state.projects,
}));
vi.mock("../topicsCsv", async (importOriginal) => ({
  ...(await importOriginal()),
  saveCsv: vi.fn(),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureDenied: (feature) => state.denied.has(feature),
}));
vi.mock(
  "src/sections/projects/Insights/insightsApi",
  async (importOriginal) => ({
    ...(await importOriginal()),
    collectRunUnits: vi.fn(async () => state.rows),
  }),
);
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));

import { enqueueSnackbar } from "notistack";
import { collectRunUnits } from "src/sections/projects/Insights/insightsApi";
import { readHandoff } from "src/sections/projects/observeHandoff";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { saveCsv } from "../topicsCsv";
import { setTopicsExploreOverride } from "../../topicsExploreFlag";
import { setTopicsLiveOverride } from "../../topicsLiveFlag";
import OutcomeBar from "../OutcomeBars";
import TopicsOverview from "../TopicsOverview";
import { trendValues } from "../topicTrendModel";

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
  setTopicsExploreOverride(false);
  setTopicsLiveOverride(false);
  state.byLens = {};
  state.lenses = [];
  state.sources = {};
  state.projects = { data: [] };
  state.denied = new Set();
  state.rows = ["u1", "u2", "u3"].map((id) => ({ unit_id: id, time: "t" }));
  vi.mocked(saveCsv).mockReset();
  vi.mocked(enqueueSnackbar).mockReset();
  vi.mocked(trackEvent).mockClear();
  vi.mocked(collectRunUnits).mockClear();
  vi.mocked(collectRunUnits).mockImplementation(async () => state.rows);
  state.query = query({
    source: { config, run },
    overview: topicsOverview("short", config, run),
  });
  // Find text is stored per tab; no test starts with another's.
  window.sessionStorage.clear();
});

afterEach(() => {
  cleanup();
  setTopicsExploreOverride(null);
  setTopicsLiveOverride(null);
  window.sessionStorage.clear();
});

describe("TopicsOverview", () => {
  it("never silently replaces a filtered live selection with report data", () => {
    renderAt("?cohort=expired&state=empty");
    expect(
      screen.getByText(/live filters cannot be applied to a saved report/),
    ).toBeVisible();
    expect(state.lenses).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(state.lenses.length).toBeGreaterThan(0);
  });
  it("shows each topic with its sessions, labelled as a sample", () => {
    renderAt("?lens=short");
    expect(state.lenses).toContain("short");
    expect(
      screen.getByText("Where AI falls short · 3 topics"),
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
    ).toHaveAttribute("href", `${HUB}/p1/topics/short/a55e9078defc`);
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
    fireEvent.click(screen.getByRole("button", { name: "How users feel" }));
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
    expect(screen.getByText("From report · no sample yet")).toBeInTheDocument();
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
    expect(screen.queryAllByRole("link", { name: "Run report" })).toHaveLength(
      actions,
    );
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
    [
      "running",
      () => {
        screen.getByText("Report running");
        screen.getByText("From report · sample of 1,000 · running");
        expect(screen.queryByRole("link", { name: "Run report" })).toBeNull();
      },
    ],
    [
      "failed",
      () => {
        screen.getByText("Last report failed");
        screen.getByRole("link", { name: "Run report" });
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

// The page's URL search, shown so a test can read what the page wrote.
// data-navigation is how it last got there: PUSH, REPLACE or POP.
// data-key changes with every new location, a replace of the same URL too.
function UrlProbe() {
  const { search, key } = useLocation();
  const navigationType = useNavigationType();
  return (
    <output data-testid="url" data-navigation={navigationType} data-key={key}>
      {search}
    </output>
  );
}

const urlPage = (search) => (
  <ThemeProvider theme={theme}>
    <MemoryRouter initialEntries={[`${HUB}/p1/topics${search}`]}>
      <Routes>
        <Route
          path={`${HUB}/:observeId/topics`}
          element={
            <>
              <TopicsOverview />
              <UrlProbe />
            </>
          }
        />
      </Routes>
    </MemoryRouter>
  </ThemeProvider>
);
const renderWithUrl = (search) => render(urlPage(search));
const urlParams = () =>
  new URLSearchParams(screen.getByTestId("url").textContent);

// Three topics with outcomes, most sessions first: Billing 10 (1
// unresolved, 80% resolved), account access 6 (3, 33%), Refunds 4 (2, 25%).
const toolbarOverview = topicsOverview("want", config, {
  ...run,
  result: {
    totals: { count: 20 },
    categories: [
      {
        id: "b",
        name: "Billing",
        level: 1,
        stats: {
          count: 10,
          share: 0.5,
          outcomes: { resolved: 8, unresolved: 1 },
        },
      },
      {
        id: "a",
        name: "account access",
        level: 1,
        stats: {
          count: 6,
          share: 0.3,
          outcomes: { resolved: 2, abandoned: 3 },
        },
      },
      {
        id: "r",
        name: "Refunds",
        level: 1,
        stats: {
          count: 4,
          share: 0.2,
          outcomes: { resolved: 1, unresolved: 2, escalated: 1 },
        },
      },
    ],
  },
});

// The topic ids of the rows, top to bottom.
const rowIds = () =>
  screen
    .getAllByRole("link")
    .map((a) => a.getAttribute("href"))
    .filter((href) => href.startsWith(`${HUB}/p1/topics/want/`))
    .map((href) => href.split("/").pop());

const FIND = "Find a topic by name";
// Opens the Find box with the magnifier and types the text into it.
const find = (text) => {
  fireEvent.click(screen.getByRole("button", { name: FIND }));
  fireEvent.change(screen.getByRole("textbox", { name: FIND }), {
    target: { value: text },
  });
};

describe("TopicsOverview toolbar", () => {
  beforeEach(() => {
    state.query = query({ source: { config, run }, overview: toolbarOverview });
  });

  it.each([
    ["Most sessions", "", ["b", "a", "r"]],
    ["Most unresolved", "&sort=unresolved", ["a", "r", "b"]],
    ["Lowest resolution", "&sort=resolution", ["r", "a", "b"]],
    ["Name A–Z", "&sort=name", ["a", "b", "r"]],
  ])("orders the rows by %s", (label, search, order) => {
    renderWithUrl(`?lens=want${search}`);
    expect(rowIds()).toEqual(order);
    expect(
      screen.getByRole("button", { name: `Sort: ${label}` }),
    ).toBeInTheDocument();
  });

  it("keeps the sort in ?sort=, and leaves the default out", async () => {
    renderWithUrl("?lens=want");
    fireEvent.click(
      screen.getByRole("button", { name: "Sort: Most sessions" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Name A–Z" }));
    expect(urlParams().get("sort")).toBe("name");
    // Found once the menu has closed and the page is readable again.
    const button = await screen.findByRole("button", {
      name: "Sort: Name A–Z",
    });
    expect(rowIds()).toEqual(["a", "b", "r"]);
    fireEvent.click(button);
    fireEvent.click(screen.getByRole("menuitem", { name: "Most sessions" }));
    expect(urlParams().has("sort")).toBe(false);
    expect(urlParams().get("lens")).toBe("want");
    await screen.findByRole("button", { name: "Sort: Most sessions" });
    expect(rowIds()).toEqual(["b", "a", "r"]);
  });

  it("offers no outcome order on a lens with no outcomes", () => {
    // Name order would put Account first; most sessions puts Shipping.
    const overview = topicsOverview("want", config, {
      ...run,
      result: {
        totals: { count: 10 },
        categories: [
          { id: "a", name: "Account", level: 1, stats: { count: 3 } },
          { id: "s", name: "Shipping", level: 1, stats: { count: 7 } },
        ],
      },
    });
    state.query = query({ source: { config, run }, overview });
    renderWithUrl("?lens=want&sort=unresolved");
    expect(rowIds()).toEqual(["s", "a"]);
    fireEvent.click(
      screen.getByRole("button", { name: "Sort: Most sessions" }),
    );
    expect(
      screen.getByRole("menuitem", { name: "Most unresolved" }),
    ).toHaveAttribute("aria-disabled", "true");
    expect(
      screen.getByRole("menuitem", { name: "Lowest resolution" }),
    ).toHaveAttribute("aria-disabled", "true");
    expect(
      screen.getByRole("menuitem", { name: "Name A–Z" }),
    ).not.toHaveAttribute("aria-disabled", "true");
  });

  it("finds topics by name as you type, with the matches' sessions", () => {
    renderWithUrl("?lens=want");
    fireEvent.click(screen.getByRole("button", { name: FIND }));
    // Opened by a click, the box takes focus.
    expect(screen.getByRole("textbox", { name: FIND })).toHaveFocus();
    fireEvent.change(screen.getByRole("textbox", { name: FIND }), {
      target: { value: "AC" },
    });
    expect(rowIds()).toEqual(["a"]);
    expect(screen.getByText("6 sessions · “AC”")).toBeInTheDocument();
    // The title still counts every topic of the lens.
    expect(screen.getByText("What users want · 3 topics")).toBeInTheDocument();
  });

  it("holds the search in the page, not the URL", () => {
    renderWithUrl("?lens=want&sort=name");
    find("Refunds");
    expect(rowIds()).toEqual(["r"]);
    expect(urlParams().has("q")).toBe(false);
    expect(screen.getByTestId("url").textContent).toBe("?lens=want&sort=name");
  });

  // Links from when the search was kept in the URL, as ?q=.
  it("opens a linked search in Find, then takes q out of the URL in place", () => {
    renderWithUrl("?lens=want&sort=name&q=bill");
    // Filtered as the link was, from the first render.
    expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("bill");
    expect(rowIds()).toEqual(["b"]);
    // The same history entry, its lens and sort kept.
    expect(screen.getByTestId("url").textContent).toBe("?lens=want&sort=name");
    expect(screen.getByTestId("url")).toHaveAttribute(
      "data-navigation",
      "REPLACE",
    );
    // Editing and clearing stay in the page.
    fireEvent.change(screen.getByRole("textbox", { name: FIND }), {
      target: { value: "ref" },
    });
    expect(rowIds()).toEqual(["r"]);
    expect(screen.getByTestId("url").textContent).toBe("?lens=want&sort=name");
    const box = screen.getByRole("textbox", { name: FIND });
    box.focus();
    fireEvent.keyDown(box, { key: "Escape" });
    expect(rowIds()).toEqual(["a", "b", "r"]);
    expect(screen.getByTestId("url").textContent).toBe("?lens=want&sort=name");
  });

  it("shows no match for a linked search that matches no topic", () => {
    renderWithUrl("?lens=want&q=zzz");
    expect(rowIds()).toEqual([]);
    expect(
      screen.getByText("No topic name contains “zzz”"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("url").textContent).toBe("?lens=want");
  });

  it("keeps a linked search on the page when changing lens or sort", () => {
    renderWithUrl("?lens=want&sort=name&q=bill");
    expect(rowIds()).toEqual(["b"]);
    fireEvent.click(screen.getByRole("button", { name: /^How users feel/ }));
    expect(screen.getByTestId("url").textContent).toBe("?lens=feel&sort=name");
    expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("bill");
    fireEvent.click(screen.getByRole("button", { name: "Sort: Name A–Z" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Most sessions" }));
    expect(screen.getByTestId("url").textContent).toBe("?lens=feel");
  });

  it("clears the search on Escape", () => {
    renderWithUrl("?lens=want");
    find("bill");
    const box = screen.getByRole("textbox", { name: FIND });
    expect(box).toHaveValue("bill");
    expect(rowIds()).toEqual(["b"]);
    box.focus();
    fireEvent.keyDown(box, { key: "Escape" });
    expect(rowIds()).toEqual(["b", "a", "r"]);
    expect(screen.queryByRole("textbox", { name: FIND })).toBeNull();
    // Focus goes back to the magnifier, not to the page.
    expect(screen.getByRole("button", { name: FIND })).toHaveFocus();
  });

  it("reopens the box with its text, unfocused, when the tools return", () => {
    const { rerender } = renderWithUrl("?lens=want");
    find("bill");
    // The tools hide while the report reloads.
    state.query = { ...state.query, isLoading: true };
    rerender(urlPage("?lens=want"));
    expect(screen.queryByRole("textbox", { name: FIND })).toBeNull();
    state.query = { ...state.query, isLoading: false };
    rerender(urlPage("?lens=want"));
    const box = screen.getByRole("textbox", { name: FIND });
    expect(box).toHaveValue("bill");
    // Not opened by a click, the box leaves focus where it was.
    expect(box).not.toHaveFocus();
    expect(rowIds()).toEqual(["b"]);
  });

  it("keeps the box open when its text is deleted", () => {
    renderWithUrl("?lens=want");
    find("b");
    fireEvent.change(screen.getByRole("textbox", { name: FIND }), {
      target: { value: "" },
    });
    expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("");
    expect(rowIds()).toEqual(["b", "a", "r"]);
  });

  it("clears the search with ×", () => {
    renderWithUrl("?lens=want");
    find("bill");
    fireEvent.click(screen.getByRole("button", { name: "Clear search" }));
    expect(rowIds()).toEqual(["b", "a", "r"]);
    expect(screen.queryByText(/sessions? · “/)).toBeNull();
    expect(screen.getByRole("button", { name: FIND })).toHaveFocus();
  });

  it("counts one matching session as 1 session", () => {
    state.query = query({
      source: { config, run },
      overview: billing({ count: 1 }),
    });
    renderWithUrl("?lens=want");
    find("bill");
    expect(screen.getByText("1 session · “bill”")).toBeInTheDocument();
  });

  it("says when no topic name matches, with Clear search", () => {
    renderWithUrl("?lens=want");
    find("zzz");
    expect(rowIds()).toEqual([]);
    // Announced, with no empty column headers above it.
    expect(
      screen
        .getByText("No topic name contains “zzz”")
        .closest('[role="status"]'),
    ).not.toBeNull();
    expect(screen.queryByText("Topic")).toBeNull();
    expect(screen.queryByText(/sessions · “/)).toBeNull();
    // The × has no text; this is the link-style button by the message.
    fireEvent.click(screen.getByText("Clear search"));
    expect(rowIds()).toEqual(["b", "a", "r"]);
    expect(screen.queryByRole("textbox", { name: FIND })).toBeNull();
  });

  it("reads the sort from the URL and keeps sort and search across lenses", () => {
    renderWithUrl("?lens=want&sort=name");
    find("n");
    expect(
      screen.getByRole("button", { name: "Sort: Name A–Z" }),
    ).toBeInTheDocument();
    expect(rowIds()).toEqual(["a", "b", "r"]);
    fireEvent.click(screen.getByRole("button", { name: /^How users feel/ }));
    expect(urlParams().get("lens")).toBe("feel");
    expect(urlParams().get("sort")).toBe("name");
    expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("n");
  });

  it("exports every topic in the chosen order as CSV, then says so", () => {
    state.projects = { data: [{ value: "p1", label: "Alpha Project" }] };
    renderWithUrl("?lens=want&sort=name");
    find("bill");
    fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Export CSV" }));
    expect(saveCsv).toHaveBeenCalledTimes(1);
    const [csv, fileName] = vi.mocked(saveCsv).mock.calls[0];
    expect(fileName).toBe("topics-alpha-project-want.csv");
    const lines = csv.split("\n");
    expect(lines[0]).toBe(
      `"From report ${config.id}: sample of 108 sessions, as of ${run.finished_at}"`,
    );
    expect(lines.slice(2).map((line) => line.split(",")[0])).toEqual([
      '"account access"',
      '"Billing"',
      '"Refunds"',
    ]);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Exported 3 topics to topics-alpha-project-want.csv",
      { variant: "success" },
    );
  });

  it("names the CSV by project id until the project list has it", () => {
    renderWithUrl("?lens=want");
    fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Export CSV" }));
    expect(vi.mocked(saveCsv).mock.calls[0][1]).toBe("topics-p1-want.csv");
  });

  it("exports the report of the lens switched to", () => {
    // The feel lens has its own report, with one topic.
    state.byLens = {
      feel: query({
        source: { config, run },
        overview: billing({ count: 4, share: 1 }),
      }),
    };
    renderWithUrl("?lens=want");
    fireEvent.click(screen.getByRole("button", { name: /^How users feel/ }));
    expect(screen.getByText("How users feel · 1 topic")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Export CSV" }));
    const [csv, fileName] = vi.mocked(saveCsv).mock.calls[0];
    expect(fileName).toBe("topics-p1-feel.csv");
    const rows = csv.split("\n").slice(2);
    expect(rows.map((line) => line.split(",")[0])).toEqual(['"Billing"']);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Exported 1 topic to topics-p1-feel.csv",
      { variant: "success" },
    );
  });

  it("counts each lens's topics and describes it in a tooltip", async () => {
    const { distribution } = config.latest_run;
    state.sources = {
      want: { config, run },
      short: {
        config,
        run: {
          ...config.latest_run,
          distribution: [
            ...distribution.slice(0, 2),
            { category_id: "o", name: "Other", count: 9, status: "active" },
          ],
        },
      },
      feel: null,
    };
    renderWithUrl("?lens=want");
    // The open lens counts what it shows; Other is never a topic.
    expect(
      screen.getByRole("button", { name: /^What users want\s*3$/ }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /^Where AI falls short\s*2$/ }),
    ).toBeInTheDocument();
    // No finished report, no count.
    expect(
      screen.getByRole("button", { name: "How users feel" }),
    ).toBeInTheDocument();
    fireEvent.mouseOver(screen.getByText("Where AI falls short"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Groups sessions by the way the AI fell short",
    );
    // The tooltip is on the button itself, so focus reaches it too.
    expect(
      screen.getByRole("button", { name: /^Where AI falls short/ }),
    ).toHaveAccessibleDescription(
      "Groups sessions by the way the AI fell short",
    );
  });

  const expectNoTools = () => {
    expect(screen.queryByRole("button", { name: /^Sort:/ })).toBeNull();
    expect(screen.queryByRole("button", { name: FIND })).toBeNull();
    expect(
      screen.queryByRole("button", { name: "More topic actions" }),
    ).toBeNull();
  };

  it.each([
    ["a lens with no report", () => query(), "No report yet"],
    [
      "a report with no topics",
      () =>
        query({
          source: { config, run },
          overview: { ...toolbarOverview, topics: [] },
        }),
      "No topics in this report",
    ],
  ])("shows no tools on %s, with no topics to act on", (_, make, text) => {
    state.query = make();
    renderWithUrl("?lens=want");
    expect(screen.getByText(text)).toBeInTheDocument();
    expectNoTools();
  });

  it("takes the tools away when the shown report fails to refresh", () => {
    const { rerender } = renderWithUrl("?lens=want");
    expect(
      screen.getByRole("button", { name: "More topic actions" }),
    ).toBeInTheDocument();
    // The query keeps the report it read before the refresh failed.
    state.query = { ...state.query, isError: true };
    rerender(urlPage("?lens=want"));
    expect(screen.getByText("Could not load topics")).toBeInTheDocument();
    expectNoTools();
  });

  it.each([
    ["the overview", () => {}, () => {}, 0],
    ["a search with no match", () => {}, () => find("zzz"), 0],
    [
      "a lens with no report",
      () => {
        state.query = query();
      },
      () => {},
      1,
    ],
  ])("offers at most one primary action on %s", (_, setup, after, count) => {
    setup();
    const { container } = renderWithUrl("?lens=want");
    after();
    expect(container.querySelectorAll(".MuiButton-contained")).toHaveLength(
      count,
    );
  });
});

// A topic page whose button goes Back, as the browser's Back button does.
function TopicWithBack() {
  const navigate = useNavigate();
  const { topicId } = useParams();
  return (
    <button type="button" onClick={() => navigate(-1)}>
      {`Back from ${topicId}`}
    </button>
  );
}

// Observe Insights, a page that is not a topic, with a button that goes Back.
function ReportsWithBack() {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate(-1)}>
      Back from reports
    </button>
  );
}

// Beside the overview, a button that goes Back, as the browser's Back does.
function OverviewBack() {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate(-1)}>
      Back from topics
    </button>
  );
}

const renderWithBack = (search) =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={[`${HUB}/p1/topics${search}`]}>
        <Routes>
          <Route
            path={`${HUB}/:observeId/topics`}
            element={
              <>
                <TopicsOverview />
                <UrlProbe />
                <OverviewBack />
              </>
            }
          />
          <Route
            path={`${HUB}/:observeId/topics/:lens/:topicId`}
            element={<TopicWithBack />}
          />
          <Route
            path={`${HUB}/:observeId/reports`}
            element={<ReportsWithBack />}
          />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );

// The row link of a topic of the want lens.
const rowLink = (id) =>
  screen
    .getAllByRole("link")
    .find((a) => a.getAttribute("href") === `${HUB}/p1/topics/want/${id}`);

// Finds "ref", opens Refunds by its row link, and comes Back to the search.
const backToRef = () => {
  find("ref");
  fireEvent.click(rowLink("r"));
  fireEvent.click(screen.getByRole("button", { name: "Back from r" }));
  expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("ref");
  expect(rowIds()).toEqual(["r"]);
};

// Leaves for Observe Insights by the sample label, then comes Back.
const reportsAndBack = () => {
  fireEvent.click(
    screen.getByRole("link", { name: sampleText(toolbarOverview.sample) }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Back from reports" }));
};

// The session storage key the page keeps project p1's Find text under.
const STORED_FIND = "insights-topics-find:p1";
// Clears the search with the box's ×.
const clearBox = () =>
  fireEvent.click(screen.getByRole("button", { name: "Clear search" }));
// Changes the open box's text to "bil".
const typeBil = () =>
  fireEvent.change(screen.getByRole("textbox", { name: FIND }), {
    target: { value: "bil" },
  });

describe("TopicsOverview Back from a topic", () => {
  beforeEach(() => {
    state.query = query({ source: { config, run }, overview: toolbarOverview });
  });

  it.each([
    ["its row link", () => fireEvent.click(rowLink("r"))],
    [
      "a segment of its bar",
      () => fireEvent.click(barOf(/^Refunds/).firstChild),
    ],
    [
      "its row menu",
      () => {
        fireEvent.click(
          screen.getByRole("button", { name: "Refunds actions" }),
        );
        fireEvent.click(screen.getByRole("menuitem", { name: "Open topic" }));
      },
    ],
  ])(
    "keeps the search when a topic opened from %s is left with Back",
    (_, open) => {
      renderWithBack("?lens=want&sort=name");
      find("ref");
      expect(rowIds()).toEqual(["r"]);
      open();
      // The topic page is its own entry.
      fireEvent.click(screen.getByRole("button", { name: "Back from r" }));
      expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("ref");
      expect(rowIds()).toEqual(["r"]);
      // Still not in the URL; lens and sort as they were.
      expect(screen.getByTestId("url").textContent).toBe(
        "?lens=want&sort=name",
      );
      expect(screen.getByTestId("url")).toHaveAttribute(
        "data-navigation",
        "POP",
      );
    },
  );

  it("never brings back a search cleared after Back when the page is left another way", () => {
    renderWithBack("?lens=want&sort=name");
    backToRef();
    clearBox();
    // Changed in the page; the URL is as it was.
    expect(screen.getByTestId("url").textContent).toBe("?lens=want&sort=name");
    reportsAndBack();
    expect(screen.queryByRole("textbox", { name: FIND })).toBeNull();
    expect(rowIds()).toEqual(["a", "b", "r"]);
  });

  it("brings back a search edited after Back, not the one before, when the page is left another way", () => {
    renderWithBack("?lens=want&sort=name");
    backToRef();
    typeBil();
    expect(screen.getByTestId("url").textContent).toBe("?lens=want&sort=name");
    reportsAndBack();
    expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("bil");
    expect(rowIds()).toEqual(["b"]);
  });

  it.each([
    ["edited", typeBil],
    ["cleared", clearBox],
  ])(
    "keeps the location as it is when the search is %s after Back",
    (_, change) => {
      renderWithBack("?lens=want&sort=name");
      backToRef();
      expect(screen.getByTestId("url")).toHaveAttribute(
        "data-navigation",
        "POP",
      );
      const key = screen.getByTestId("url").getAttribute("data-key");
      change();
      // No new location, not even a replace of the same URL.
      expect(screen.getByTestId("url")).toHaveAttribute("data-key", key);
      expect(screen.getByTestId("url")).toHaveAttribute(
        "data-navigation",
        "POP",
      );
      expect(screen.getByTestId("url").textContent).toBe(
        "?lens=want&sort=name",
      );
    },
  );

  it.each([
    [
      "sort",
      async () => {
        fireEvent.click(screen.getByRole("button", { name: "Sort: Name A–Z" }));
        fireEvent.click(
          screen.getByRole("menuitem", { name: "Most sessions" }),
        );
        expect(screen.getByTestId("url").textContent).toBe("?lens=want");
        // Found once the menu has closed and the page is readable again.
        await screen.findByRole("button", { name: "Sort: Most sessions" });
      },
    ],
    [
      "lens",
      async () => {
        fireEvent.click(
          screen.getByRole("button", { name: /^How users feel/ }),
        );
        expect(screen.getByTestId("url").textContent).toBe(
          "?lens=feel&sort=name",
        );
      },
    ],
  ])(
    "never brings back a search cleared after Back and a %s change, however the page is reached again",
    async (_, change) => {
      renderWithBack("?lens=want&sort=name");
      backToRef();
      await change();
      clearBox();
      expect(window.sessionStorage.getItem(STORED_FIND)).toBeNull();
      // Back to the entry Refunds was opened from: the search stays cleared.
      fireEvent.click(screen.getByRole("button", { name: "Back from topics" }));
      expect(screen.getByTestId("url").textContent).toBe(
        "?lens=want&sort=name",
      );
      expect(screen.queryByRole("textbox", { name: FIND })).toBeNull();
      // Away to Reports and Back to that entry: still cleared, every row.
      reportsAndBack();
      expect(screen.getByTestId("url").textContent).toBe(
        "?lens=want&sort=name",
      );
      expect(screen.queryByRole("textbox", { name: FIND })).toBeNull();
      expect(rowIds()).toEqual(["a", "b", "r"]);
    },
  );

  it("keeps a search edited after Back when it opens the next topic", () => {
    renderWithBack("?lens=want&sort=name");
    backToRef();
    fireEvent.change(screen.getByRole("textbox", { name: FIND }), {
      target: { value: "bil" },
    });
    expect(rowIds()).toEqual(["b"]);
    fireEvent.click(rowLink("b"));
    fireEvent.click(screen.getByRole("button", { name: "Back from b" }));
    expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("bil");
    expect(rowIds()).toEqual(["b"]);
  });

  it("keeps a linked search, over an older stored one, when the page is left and Back", () => {
    window.sessionStorage.setItem(STORED_FIND, "ref");
    renderWithBack("?lens=want&sort=name&q=bill");
    expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("bill");
    expect(rowIds()).toEqual(["b"]);
    expect(screen.getByTestId("url").textContent).toBe("?lens=want&sort=name");
    reportsAndBack();
    expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("bill");
    expect(rowIds()).toEqual(["b"]);
  });

  it("finds topics in the page when session storage throws", () => {
    const blocked = () => {
      throw new Error("storage blocked");
    };
    const getItem = vi
      .spyOn(Storage.prototype, "getItem")
      .mockImplementation(blocked);
    const setItem = vi
      .spyOn(Storage.prototype, "setItem")
      .mockImplementation(blocked);
    const removeItem = vi
      .spyOn(Storage.prototype, "removeItem")
      .mockImplementation(blocked);
    try {
      renderWithBack("?lens=want&sort=name");
      expect(getItem).toHaveBeenCalledWith(STORED_FIND);
      find("ref");
      expect(setItem).toHaveBeenCalledWith(STORED_FIND, "ref");
      expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("ref");
      expect(rowIds()).toEqual(["r"]);
      // The failed write above also tried a removal; only Clear's counts.
      removeItem.mockClear();
      clearBox();
      expect(removeItem).toHaveBeenCalledWith(STORED_FIND);
      expect(rowIds()).toEqual(["a", "b", "r"]);
      // With nothing stored, Back from a topic opens the page unfiltered.
      find("bil");
      expect(rowIds()).toEqual(["b"]);
      fireEvent.click(rowLink("b"));
      fireEvent.click(screen.getByRole("button", { name: "Back from b" }));
      expect(rowIds()).toEqual(["a", "b", "r"]);
    } finally {
      getItem.mockRestore();
      setItem.mockRestore();
      removeItem.mockRestore();
    }
  });

  it("never brings back an older stored search when storing an edit fails", () => {
    window.sessionStorage.setItem(STORED_FIND, "ref");
    // Storage still reads, but a write fails, as when it is full.
    const setItem = vi
      .spyOn(Storage.prototype, "setItem")
      .mockImplementation(() => {
        throw new DOMException("Quota exceeded", "QuotaExceededError");
      });
    try {
      renderWithBack("?lens=want&sort=name");
      expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("ref");
      expect(rowIds()).toEqual(["r"]);
      typeBil();
      expect(setItem).toHaveBeenCalledWith(STORED_FIND, "bil");
      expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("bil");
      expect(rowIds()).toEqual(["b"]);
      expect(window.sessionStorage.getItem(STORED_FIND)).toBeNull();
      // Back from a topic opens the page unfiltered, not with "ref".
      fireEvent.click(rowLink("b"));
      fireEvent.click(screen.getByRole("button", { name: "Back from b" }));
      expect(screen.queryByRole("textbox", { name: FIND })).toBeNull();
      expect(rowIds()).toEqual(["a", "b", "r"]);
    } finally {
      setItem.mockRestore();
    }
  });
});

// Where a hand-off landed: its path and search.
function Landed() {
  const { pathname, search } = useLocation();
  return <output data-testid="landed">{`${pathname}${search}`}</output>;
}

const renderWithMenu = (search = "?lens=short") =>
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
          <Route path="*" element={<Landed />} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
const landed = () =>
  new URL(screen.getByTestId("landed").textContent, "http://x");

const NAME = "Unverified Claims and Fabricated Facts";
const TOPIC_ID = "a55e9078defc";
const openMenu = () =>
  fireEvent.click(screen.getByRole("button", { name: `${NAME} actions` }));

describe("TopicsOverview row menu", () => {
  beforeEach(() => {
    state.query = query({
      source: { config, run },
      run,
      overview: topicsOverview("short", config, run),
    });
  });

  it("opens beside the row link, never opening the topic itself", () => {
    renderWithMenu();
    const button = screen.getByRole("button", { name: `${NAME} actions` });
    expect(screen.getByRole("link", { name: FIRST })).not.toContainElement(
      button,
    );
    openMenu();
    expect(screen.queryByText(/^Topic short/)).toBeNull();
    expect(
      screen.getAllByRole("menuitem").map((item) => item.textContent),
    ).toEqual(["Open topic", "Explain in Insights", "Check every session"]);
    fireEvent.click(screen.getByRole("menuitem", { name: "Open topic" }));
    expect(screen.getByText(`Topic short/${TOPIC_ID}`)).toBeInTheDocument();
  });

  it("explains a topic in Observe Insights over its sessions", async () => {
    renderWithMenu();
    openMenu();
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Explain in Insights" }),
    );
    await waitFor(() => expect(landed().pathname).toBe(`${HUB}/p1/reports`));
    expect(collectRunUnits).toHaveBeenCalledWith(
      run.id,
      { category_id: TOPIC_ID },
      expect.anything(),
    );
    expect(landed().searchParams.get("new")).toBe("1");
    const seed = readHandoff(landed().searchParams.get("seed"));
    expect(seed).toMatchObject({
      unit: "sessions",
      question: `Why do sessions end up in “${NAME}”?`,
      source: `Topics: ${NAME}`,
    });
    expect(seed.population.map((row) => row.id)).toEqual(["u1", "u2", "u3"]);
    expect(trackEvent).toHaveBeenCalledWith(Events.topicsBridgeClicked, {
      project_id: "p1",
      lens: "short",
      to: "reports",
      from: "overview",
    });
  });

  it("checks a topic's sessions in Observe Ask", async () => {
    renderWithMenu();
    openMenu();
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Check every session" }),
    );
    await waitFor(() => expect(landed().pathname).toBe(`${HUB}/p1/ask`));
    const seed = readHandoff(landed().searchParams.get("seed"));
    expect(seed).toMatchObject({
      unit: "sessions",
      source: "Topics",
      label: `Topic is ${NAME} · 3 sessions`,
      questions: [
        { question: `Is this session about “${NAME}”?`, answerType: "yes_no" },
      ],
    });
    expect(seed.population.map((row) => row.id)).toEqual(["u1", "u2", "u3"]);
    expect(trackEvent).toHaveBeenCalledWith(Events.topicsBridgeClicked, {
      project_id: "p1",
      lens: "short",
      to: "ask",
      from: "overview",
    });
  });

  it("marks Check every session when Instant eval is denied", () => {
    state.denied = new Set(["instant_eval"]);
    renderWithMenu();
    openMenu();
    expect(
      within(
        screen.getByRole("menuitem", { name: /^Check every session/ }),
      ).getByRole("img", { name: "Enterprise feature" }),
    ).toBeInTheDocument();
  });

  it("marks nothing when Instant eval is allowed", () => {
    renderWithMenu();
    openMenu();
    expect(
      screen.queryByRole("img", { name: "Enterprise feature" }),
    ).toBeNull();
  });

  it("shows a failed collect as a dismissable error and stays", async () => {
    vi.mocked(collectRunUnits).mockImplementation(async () => {
      throw new Error("down");
    });
    renderWithMenu();
    openMenu();
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Explain in Insights" }),
    );
    const alert = await screen.findByRole("alert");
    expect(screen.queryByTestId("landed")).toBeNull();
    expect(screen.getByText("Where AI falls short · 3 topics")).toBeVisible();
    fireEvent.click(within(alert).getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
