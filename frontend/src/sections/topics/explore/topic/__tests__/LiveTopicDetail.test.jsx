import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  MemoryRouter,
  Outlet,
  Route,
  Routes,
  useLocation,
} from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { createLiveCohorts } from "../../live/liveCohort";
import { liveTopicPath } from "../../live/liveModel";
import LiveTopicDetail from "../LiveTopicDetail";

const h = vi.hoisted(() => ({
  mode: "model",
  whyOn: true,
  detail: vi.fn(),
  sessions: vi.fn(),
  transcript: vi.fn(),
  why: vi.fn(),
  plan: vi.fn(),
  units: vi.fn(),
  chart: vi.fn(),
  filter: vi.fn(),
  ask: vi.fn(),
  filterMounts: 0,
}));
vi.mock("../../api/configApi", () => ({
  useTopicsConfig: () => ({ data: { reading_mode: h.mode, unit: "sessions" } }),
}));
vi.mock("../../../why/whyList", () => ({
  useWhyInTopics: () => ({ on: h.whyOn, projectId: "p1" }),
}));
vi.mock("../../api/topicApi", () => ({
  useTopicDetail: h.detail,
  fetchTopicUnits: h.units,
}));
vi.mock("../../api/topicSessionsApi", () => ({
  useTopicSessions: h.sessions,
  useTranscript: (...args) => h.transcript(...args),
}));
// The hand-off's seed, as Ask would receive it.
vi.mock("src/sections/projects/observeHandoff", async (importOriginal) => ({
  ...(await importOriginal()),
  askLink: (...args) => {
    h.ask(...args);
    return "/asked";
  },
}));
vi.mock("../TopicFixPlan", () => ({
  default: (props) => {
    h.plan(props);
    return <section aria-label="Close the loop" />;
  },
}));
vi.mock("../CloseLoop", () => ({ CLOSE_LOOP_ID: "fix-plan" }));
vi.mock("../../../why/TopicWhyButton", () => ({
  default: (props) => {
    h.why(props);
    return <button type="button">Explain this change</button>;
  },
}));
vi.mock("../../TopicDetailSummary", () => ({
  DetailChart: (props) => {
    h.chart(props);
    return <section aria-label="Resolution rate over time" />;
  },
}));
vi.mock("../../TopicsScope", async (importOriginal) => {
  const { useEffect } = await import("react");
  return {
    ...(await importOriginal()),
    ScopeFilter: (props) => {
      h.filter(props);
      useEffect(() => {
        h.filterMounts += 1;
      }, []);
      return null;
    },
  };
});
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { INSTANT_EVAL: "instant_eval" },
  useFeatureDenied: () => false,
}));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => true,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const DAY = 86400000;
const range = {
  start: "2026-11-18T00:00:00.000Z",
  end: "2026-12-02T00:00:00.000Z",
};
const series = Array.from({ length: 14 }, (_, i) => ({
  date: new Date(Date.UTC(2026, 10, 18 + i)).toISOString().slice(0, 10),
  sessions: 900,
  measure: i < 7 ? 0.92 : 0.61,
}));
const metrics = [
  {
    id: "sessions",
    label: "Sessions",
    value: 12480,
    previous: 11774,
    delta: 0.06,
    significant: false,
    unit: "count",
    higher_is_better: true,
  },
  {
    id: "measure",
    label: "Resolution rate",
    value: 0.61,
    previous: 0.92,
    delta: -0.31,
    significant: true,
    unit: "pct",
    higher_is_better: true,
    why: { explanation_id: "e1", clickable: true },
  },
  {
    id: "users",
    label: "Users",
    value: 10395,
    previous: 9806,
    delta: 0.06,
    significant: false,
    unit: "count",
    higher_is_better: true,
  },
  {
    id: "escalated",
    label: "Escalated",
    value: 387,
    previous: 380,
    delta: 0.01,
    significant: false,
    unit: "count",
    delta_unit: "pct",
    higher_is_better: false,
    hint: "3% of this topic",
  },
  {
    id: "cost_per_session",
    label: "Cost per session",
    value: 0.049,
    previous: 0.042,
    delta: 0.17,
    significant: true,
    unit: "usd",
    higher_is_better: false,
  },
];
const panelRow = {
  field: "tenant",
  fieldType: "string",
  apiColType: "SPAN_ATTRIBUTE",
  operator: "equals",
  value: "private-filter",
};

function detail({ topic, ...rest } = {}) {
  return {
    topic: {
      id: "t1",
      lens: "want",
      name: "Refund status",
      sessions: 12480,
      chips: ["got_worse", "no_tool"],
      why: { explanation_id: "e1", clickable: true },
      ...topic,
    },
    lens: { id: "want", name: "What users want" },
    unit: "sessions",
    unit_label: { one: "session", many: "sessions" },
    metrics,
    series,
    markers: [
      {
        id: "m0",
        name: "Prompt v2.3",
        at: "2026-11-19T09:00:00+00:00",
        kind: "release",
        attributed: false,
      },
      {
        id: "m1",
        name: "Prompt v2.4",
        at: "2026-11-24T10:00:00+00:00",
        kind: "release",
        attributed: true,
        rule: "rate_gap",
      },
      {
        id: "m2",
        name: "Before the chart",
        at: "2026-10-01T10:00:00+00:00",
        kind: "release",
        attributed: true,
        rule: "rate_gap",
      },
    ],
    alert: null,
    subtopics: [],
    concentration: [],
    story: "default",
    ...rest,
  };
}

function Where() {
  const { search } = useLocation();
  return <output data-testid="where">{search}</output>;
}
const search = () =>
  new URLSearchParams(screen.getByTestId("where").textContent);

function mount({
  store,
  cohort,
  start = range.start,
  end = range.end,
  goal,
  example,
  client,
} = {}) {
  const liveCohorts = store ?? createLiveCohorts("p1", "ws");
  const url = liveTopicPath(
    {
      project_id: "p1",
      lens: "want",
      measure: "resolution_rate",
      compare: "prev7",
      cohort,
      start,
      end,
    },
    { id: "t1", ...(goal != null ? { goal } : {}) },
    undefined,
    example,
  );
  const page = (
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route element={<Outlet context={{ liveCohorts }} />}>
            <Route
              path="/dashboard/insights/:observeId/topics/:lens/:topicId"
              element={
                <>
                  <LiveTopicDetail />
                  <Where />
                </>
              }
            />
          </Route>
        </Routes>
      </MemoryRouter>
    </ThemeProvider>
  );
  render(
    client ? (
      <QueryClientProvider client={client}>{page}</QueryClientProvider>
    ) : (
      page
    ),
  );
  return liveCohorts;
}

beforeEach(() => {
  vi.clearAllMocks();
  h.mode = "model";
  h.whyOn = true;
  h.filterMounts = 0;
  h.detail.mockReturnValue({ data: detail() });
  h.sessions.mockReturnValue({ data: { rows: [], total: 0 } });
  h.transcript.mockReturnValue({ isLoading: true });
  h.units.mockResolvedValue({ unit_ids: [] });
});

describe("live topic page header", () => {
  it("shows the Topics / lens / topic crumb with both levels linked", () => {
    mount();
    const crumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    const topics = within(crumb).getByRole("link", { name: "Topics" });
    expect(topics.getAttribute("href")).toContain(
      "/dashboard/insights/p1/topics?",
    );
    const lens = within(crumb).getByRole("link", { name: "What users want" });
    expect(lens.getAttribute("href")).toContain("lens=want");
    expect(lens.getAttribute("href")).toContain("days=14");
    expect(within(crumb).getByText("Refund status")).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(
      screen.getByRole("heading", { name: "Refund status" }),
    ).toBeVisible();
  });

  it("names the kind of topic, never how it moved", () => {
    mount();
    expect(screen.getByText("No tool")).toBeVisible();
    expect(screen.queryByText("Got worse")).toBeNull();
    expect(screen.queryByText(/got_worse/)).toBeNull();
  });

  it("names where a topic came from only while it is sorting", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          chips: ["new", "from_reports"],
          first_seen_at: "2026-11-25T00:00:00+00:00",
        },
        alert: { id: "a1" },
      }),
    });
    mount();
    expect(screen.getByText("New")).toBeVisible();
    expect(screen.getByText("Alert on")).toBeVisible();
    expect(screen.queryByText("From Reports")).toBeNull();
  });

  it("keeps at most two chips", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { chips: ["sorting", "from_reports"] },
        alert: { id: "a1" },
      }),
    });
    mount();
    expect(screen.getByText("Sorting")).toBeVisible();
    expect(screen.getByText("From Reports")).toBeVisible();
    expect(screen.queryByText("Alert on")).toBeNull();
  });

  it("shows Alert on beside the kind chip", () => {
    h.detail.mockReturnValue({
      data: detail({ topic: { chips: ["got_worse"] }, alert: { id: "a1" } }),
    });
    mount();
    expect(screen.getByText("Alert on")).toBeVisible();
    expect(screen.queryByText("Got worse")).toBeNull();
  });

  it("opens a saved explanation directly as Why it dropped", () => {
    mount();
    const why = screen.getByRole("link", { name: "Why it dropped" });
    expect(why.getAttribute("href")).toBe(
      "/dashboard/insights/p1/reports/why/e1",
    );
    expect(h.why).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Fix plan" })).toBeVisible();
  });

  it("links no saved explanation while explanations are off", () => {
    h.whyOn = false;
    mount();
    expect(screen.queryByRole("link", { name: /^Why it/ })).toBeNull();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).getByText("↓ 31 pp").closest("a")).toBeNull();
    expect(h.why).toHaveBeenCalled();
  });

  it("offers a new explanation when none is saved", () => {
    h.detail.mockReturnValue({ data: detail({ topic: { why: null } }) });
    mount();
    expect(screen.queryByRole("link", { name: /^Why it/ })).toBeNull();
    expect(
      screen.getByRole("button", { name: "Explain this change" }),
    ).toBeVisible();
    expect(h.why).toHaveBeenCalledWith(
      expect.objectContaining({ measure: "resolution_rate", ...range }),
    );
  });

  it("keeps Ask and New report in the ⋯ menu, not the header", () => {
    mount();
    expect(screen.queryByRole("button", { name: "New report" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
    expect(
      screen.getByRole("menuitem", { name: "Ask about it" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "New report" }),
    ).toBeInTheDocument();
  });

  it("shows the topic's one-line description under its name", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { description: "Checking whether a refund was issued." },
      }),
    });
    mount();
    expect(screen.getByTestId("topic-description")).toHaveTextContent(
      "Checking whether a refund was issued.",
    );
  });

  it("keeps the way back and names the topic from an earlier read while it loads", () => {
    h.detail.mockReturnValue({ isLoading: true });
    const client = new QueryClient();
    client.setQueryData(["topics", "p1", "overview", { lens: "want" }], {
      topics: [
        { id: "t0", name: "Track an order" },
        { id: "t1", name: "Refund status" },
      ],
    });
    mount({ client });
    const crumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(
      within(crumb).getByRole("link", { name: "Topics" }).getAttribute("href"),
    ).toContain("/dashboard/insights/p1/topics?");
    expect(within(crumb).getByText("Refund status")).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(
      screen.getByRole("heading", { name: "Refund status" }),
    ).toBeVisible();
    // Only the numbers wait for the topic's own read.
    expect(screen.getByLabelText("Loading topic metrics")).toBeInTheDocument();
  });

  it("keeps the way back while it loads, even with no earlier read", () => {
    h.detail.mockReturnValue({ isLoading: true });
    mount();
    const crumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(within(crumb).getByRole("link", { name: "Topics" })).toBeVisible();
    expect(screen.queryByRole("heading")).toBeNull();
  });

  it("names the topic in the hand-off, and its size when only the newest go", async () => {
    h.units.mockResolvedValue({
      unit: "sessions",
      unit_ids: ["u1", "u2"],
      truncated: true,
    });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Ask about it" }));
    await waitFor(() => expect(h.ask).toHaveBeenCalled());
    const [, seed] = h.ask.mock.calls[0];
    // Ask leads with the count, so the label never repeats it.
    expect(seed.label).toBe("Refund status · newest of 12,480");
    expect(seed.population).toHaveLength(2);
  });

  it("names only the topic when every session is handed over", async () => {
    h.units.mockResolvedValue({
      unit: "sessions",
      unit_ids: ["u1"],
      truncated: false,
    });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Ask about it" }));
    await waitFor(() => expect(h.ask).toHaveBeenCalled());
    expect(h.ask.mock.calls[0][1].label).toBe("Refund status");
  });

  it("hands the topic's sessions to Ask from the ⋯ menu", async () => {
    mount();
    fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Ask about it" }));
    expect(
      await screen.findByText("No retained sessions to open."),
    ).toBeVisible();
    expect(h.units).toHaveBeenCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ ...range, limit: 1000 }),
      expect.any(AbortSignal),
    );
  });
});

describe("live topic metric strip", () => {
  // Each chip is written as the topic lists write a change: points on a
  // rate ("↓ 31 pp"), the amount on money ("↑ $0.0070") and the relative
  // change on a count ("↑ 6%").
  it("shows each change as a short chip, coloured only when it matters", () => {
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).getByText("12,480")).toBeVisible();
    expect(within(strip).getByText("61%")).toBeVisible();
    const drop = within(strip).getByText("↓ 31 pp");
    expect(drop.closest(".MuiChip-root")).toHaveClass("MuiChip-colorError");
    // The resolution drop opens its saved explanation.
    expect(drop.closest("a").getAttribute("href")).toBe(
      "/dashboard/insights/p1/reports/why/e1",
    );
    // $0.042 → $0.049: the amount, as the lists show it, not "↑ 17%".
    const cost = within(strip).getByText("↑ $0.0070");
    expect(cost.closest(".MuiChip-root")).toHaveClass("MuiChip-colorError");
    expect(cost.closest("a")).toBeNull();
    // Sessions and users never take a colour on this lens.
    const volume = within(strip).getAllByText("↑ 6%");
    expect(volume).toHaveLength(2);
    volume.forEach((chip) => {
      expect(chip.closest(".MuiChip-root")).not.toHaveClass(
        "MuiChip-colorError",
      );
      expect(chip.closest(".MuiChip-root")).not.toHaveClass(
        "MuiChip-colorSuccess",
      );
    });
    // Escalated moves by its share, in points.
    const escalated = within(strip).getByText("↑ 1 pp");
    expect(escalated.closest(".MuiChip-root")).not.toHaveClass(
      "MuiChip-colorError",
    );
    expect(screen.queryByText(/Previous ·/)).toBeNull();
  });

  it("shows a rate's move under half a point as the lists do", () => {
    h.detail.mockReturnValue({
      data: detail({
        metrics: [
          {
            ...metrics[1],
            value: 0.614,
            previous: 0.61,
            delta: 0.004,
            significant: false,
          },
          { ...metrics[3], delta: 0 },
        ],
      }),
    });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    // "↑ <1 pp", as deltaText writes it, never a "–" that says no change.
    const small = within(strip).getByText("↑ <1 pp");
    expect(small.closest(".MuiChip-root")).not.toHaveClass(
      "MuiChip-colorSuccess",
    );
    expect(small.closest(".MuiChip-root")).not.toHaveClass(
      "MuiChip-colorError",
    );
    // A rate that did not move at all still reads "–".
    expect(within(strip).getByText("–")).toBeInTheDocument();
  });

  it("writes a score's change as its amount", () => {
    h.detail.mockReturnValue({
      data: detail({
        metrics: [
          {
            id: "measure",
            label: "Sentiment",
            value: 3.9,
            previous: 3.6,
            delta: 3.9 / 3.6 - 1,
            significant: true,
            unit: "score",
            higher_is_better: true,
          },
        ],
      }),
    });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    const chip = within(strip).getByText("↑ 0.30");
    expect(chip.closest(".MuiChip-root")).toHaveClass("MuiChip-colorSuccess");
    // Its chart names the server's 14 days, whatever the time range.
    expect(
      screen.getByRole("heading", { name: "Sentiment · last 14 days" }),
    ).toBeVisible();
  });

  it("says what the changes are against", () => {
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(
      within(strip).getByText("Changes are against the previous 7 days."),
    ).toBeVisible();
  });

  it("names the server's compare window under the chips", () => {
    h.detail.mockReturnValue({
      data: detail({
        compare: {
          mode: "prev7",
          label: "Same day last week",
          start: "2026-11-24T00:00:00+00:00",
          end: "2026-11-25T00:00:00+00:00",
          marker: null,
        },
      }),
    });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).getByText("vs Same day last week")).toBeVisible();
    expect(within(strip).queryByText(/Changes are against/)).toBeNull();
    // The chart's figures say the same window.
    expect(h.chart.mock.calls.at(-1)[0].period.tip).toContain(
      "same day last week",
    );
  });

  it("shows no chip when there is nothing to compare with", () => {
    h.detail.mockReturnValue({
      data: detail({
        metrics: metrics.map((cell) => ({
          ...cell,
          previous: null,
          delta: null,
        })),
      }),
    });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).queryByText(/[↑↓]/)).toBeNull();
    expect(within(strip).queryByText(/Changes are against/)).toBeNull();
  });
});

describe("live topic chart", () => {
  it("draws the attributed release on the day it shipped", () => {
    mount();
    const { series: drawn, marker } = h.chart.mock.calls.at(-1)[0];
    expect(drawn).toHaveLength(14);
    expect(marker).toEqual({
      cohorts: [
        { date: "2026-11-18", label: "Before" },
        { date: "2026-11-24", label: "Prompt v2.4" },
      ],
    });
  });

  it("heads the chart with the period's figures, not its first and last days", () => {
    mount();
    const props = h.chart.mock.calls.at(-1)[0];
    // 92% → 61%, as the strip's chip says; the chart's days run 92% → 61%
    // here too, but on real data its first day is not the period's rate.
    expect(props.period).toMatchObject({ from: 0.92, to: 0.61, worse: true });
    expect(props.period.tip).toContain("the previous 7 days");
    expect(props.fit).toBe(true);
    expect(props.smooth).toBe(true);
  });

  it("leaves the end value uncoloured when the move is not significant", () => {
    h.detail.mockReturnValue({
      data: detail({
        metrics: metrics.map((cell) =>
          cell.id === "measure" ? { ...cell, significant: false } : cell,
        ),
      }),
    });
    mount();
    const { period } = h.chart.mock.calls.at(-1)[0];
    expect(period).toMatchObject({ from: 0.92, to: 0.61 });
    expect(period.worse).toBeUndefined();
  });

  it("labels the chart with the server's days, whatever the time range", () => {
    h.detail.mockReturnValue({ data: detail({ series_days: 14 }) });
    mount({ start: "2026-12-01T00:00:00.000Z" });
    expect(screen.getByTestId("topic-chart-span")).toHaveTextContent(
      "Daily · last 14 days",
    );
    expect(h.chart.mock.calls.at(-1)[0].series).toHaveLength(14);
  });

  it("draws no marker when no release is attributed", () => {
    h.detail.mockReturnValue({
      data: detail({
        markers: [
          {
            id: "m1",
            name: "Prompt v2.4",
            at: "2026-11-24T10:00:00+00:00",
            attributed: false,
          },
        ],
      }),
    });
    mount();
    expect(h.chart.mock.calls.at(-1)[0].marker).toBeNull();
  });

  it("orders the sections by the topic's story", () => {
    const concentration = [
      {
        property: { key: "plan", label: "Plan" },
        kind: "measure",
        values: [{ label: "free", sessions: 40, value: 0.5, worse: true }],
      },
    ];
    h.detail.mockReturnValue({ data: detail({ concentration }) });
    mount();
    const after = (a, b) =>
      Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    const chart = screen.getByRole("region", {
      name: "Resolution rate over time",
    });
    const plan = screen.getByRole("region", { name: "Close the loop" });
    const where = screen.getByRole("heading", { name: "Plan" });
    expect(after(chart, plan)).toBe(true);
    expect(after(plan, where)).toBe(true);
  });

  it.each(["concentrated", "falls_short"])(
    "puts the chart and Close the loop before the breakdown on a %s topic",
    (story) => {
      const concentration = [
        {
          property: { key: "plan", label: "Plan" },
          kind: "measure",
          values: [{ label: "free", sessions: 40, value: 0.5, worse: true }],
        },
      ];
      h.detail.mockReturnValue({ data: detail({ concentration, story }) });
      mount();
      const after = (a, b) =>
        Boolean(
          a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING,
        );
      const chart = screen.getByRole("region", {
        name: "Resolution rate over time",
      });
      const plan = screen.getByRole("region", { name: "Close the loop" });
      const where = screen.getByRole("region", { name: "Breakdown" });
      expect(after(chart, plan)).toBe(true);
      expect(after(plan, where)).toBe(true);
    },
  );

  it("leads with where it happens on a silent failure", () => {
    const concentration = [
      {
        property: { key: "plan", label: "Plan" },
        kind: "measure",
        values: [{ label: "free", sessions: 40, value: 0.5, worse: true }],
      },
    ];
    h.detail.mockReturnValue({
      data: detail({ concentration, story: "silent" }),
    });
    mount();
    const chart = screen.getByRole("region", {
      name: "Resolution rate over time",
    });
    const where = screen.getByRole("heading", { name: "Plan" });
    expect(
      where.compareDocumentPosition(chart) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });
});

describe("live topic breakdown", () => {
  const concentration = [
    {
      property: { key: "prompt_version", label: "Prompt version" },
      kind: "incidence",
      answer: "v2.4 12% vs 4%",
      worst: { label: "v2.4", value: 0.12, rest: 0.04, sessions: 8146 },
      values: [
        { label: "v2.4", sessions: 8146, value: 0.12, worse: true },
        { label: "v2.3", sessions: 1411, value: 0.04, worse: false },
      ],
    },
  ];
  const signals = {
    reasked: { rate: 0.16, project_rate: 0.09 },
    corrected: { rate: 0.1, project_rate: 0.1 },
  };
  const cross_lens = [
    {
      lens: "short",
      topic_id: "s1",
      name: "Said it was done but the tool failed",
      sessions: 2870,
      share: 0.23,
      usual_share: 0.05,
      high: true,
    },
  ];

  it("is one card with a tab for each way it breaks the topic down", () => {
    h.detail.mockReturnValue({
      data: detail({ concentration, signals, cross_lens }),
    });
    mount();
    const card = screen.getByRole("region", { name: "Breakdown" });
    expect(
      within(card).getByRole("button", { name: "Which groups" }),
    ).toHaveAttribute("aria-pressed", "true");
    // An incidence card says what its share is, and gives the answer.
    expect(
      within(card).getByText(
        "Share of each value’s sessions that are in this topic",
      ),
    ).toBeVisible();
    expect(within(card).getByText("v2.4 12% vs 4%")).toBeVisible();
    fireEvent.click(
      within(card).getByRole("button", { name: "What users did" }),
    );
    expect(within(card).getByText("Re-asked")).toBeVisible();
    expect(within(card).getByText("7 points above average")).toBeVisible();
    expect(within(card).getByText("Same as average")).toBeVisible();
    fireEvent.click(within(card).getByRole("button", { name: "Falls short" }));
    expect(
      within(card).getByText("Said it was done but the tool failed"),
    ).toBeVisible();
  });

  it("opens a silent failure's breakdown on what users did", () => {
    h.detail.mockReturnValue({
      data: detail({ concentration, signals, story: "silent" }),
    });
    mount();
    const card = screen.getByRole("region", { name: "Breakdown" });
    expect(
      within(card).getByRole("button", { name: "What users did" }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(within(card).getByText("Re-asked")).toBeVisible();
  });

  it("shows no breakdown when the server breaks the topic down no way", () => {
    mount();
    expect(screen.queryByRole("region", { name: "Breakdown" })).toBeNull();
  });
});

describe("live topic conversations", () => {
  it("shows the outcome, one attribute, the ask and the reply that broke", () => {
    h.sessions.mockReturnValue({
      data: {
        total: 2,
        next_cursor: null,
        rows: [
          {
            unit_id: "u1",
            started_at: "2026-11-30T10:00:00+00:00",
            outcome: "unresolved",
            chips: [{ key: "plan", label: "Plan", value: "free" }],
            ask: "Where is my refund?",
            broke_reply: "Your refund was issued.",
            broke_turn: 2,
            summary: "",
          },
          {
            unit_id: "u2",
            started_at: "2026-11-29T10:00:00+00:00",
            outcome: "resolved",
            chips: [],
            ask: "",
            broke_reply: "",
            broke_turn: null,
            summary: "Refund confirmed",
          },
        ],
      },
    });
    mount();
    expect(h.sessions).toHaveBeenCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ kind: "all", page_size: 6 }),
    );
    expect(screen.getByText("Unresolved")).toBeVisible();
    expect(screen.getByText("Resolved")).toBeVisible();
    expect(screen.getByText("free").closest(".MuiChip-root")).toHaveAttribute(
      "title",
      "Plan: free",
    );
    expect(screen.getByText("Where is my refund?")).toBeVisible();
    expect(
      screen
        .getByText("Your refund was issued.")
        .closest("[title='Broke here']"),
    ).not.toBeNull();
    expect(screen.getByText("Refund confirmed")).toBeVisible();
    fireEvent.click(screen.getByText("Where is my refund?"));
    expect(search().get("example")).toBe("u1");
  });

  it("shows the reply where it broke only on a conversation that ended badly", () => {
    const row = {
      started_at: "2026-11-30T10:00:00+00:00",
      chips: [],
      broke_turn: 2,
      summary: "",
    };
    h.sessions.mockReturnValue({
      data: {
        total: 3,
        next_cursor: null,
        rows: [
          {
            ...row,
            unit_id: "u1",
            outcome: "escalated",
            ask: "Cancel my plan",
            broke_reply: "I am transferring you to a person now.",
          },
          {
            ...row,
            unit_id: "u2",
            outcome: "resolved",
            ask: "Where is my order?",
            broke_reply: "It ships tomorrow.",
          },
          {
            ...row,
            unit_id: "u3",
            outcome: "unresolved",
            ask: "Refund please",
            broke_reply: "",
          },
        ],
      },
    });
    mount();
    expect(
      screen
        .getByText("I am transferring you to a person now.")
        .closest("[title='Broke here']"),
    ).not.toBeNull();
    expect(screen.queryByText("It ships tomorrow.")).toBeNull();
    expect(screen.getAllByTitle("Broke here")).toHaveLength(1);
  });

  it("names outcomes in the project's words", () => {
    h.detail.mockReturnValue({
      data: detail({
        unit_label: { one: "run", many: "runs" },
        outcome_labels: {
          resolved: "Completed",
          partial: "Partly",
          escalated: "Returned",
          unresolved: "Failed",
          unclear: "Unclear",
        },
        subtopics: [
          {
            id: "s1",
            name: "Late refund",
            sessions: 40,
            outcomes: {
              resolved: 10,
              partial: 0,
              escalated: 10,
              unresolved: 20,
              unclear: 0,
            },
            measure: { value: 0.25 },
          },
        ],
      }),
    });
    h.sessions.mockReturnValue({
      data: {
        total: 1,
        next_cursor: null,
        rows: [
          {
            unit_id: "u1",
            started_at: "2026-11-30T10:00:00+00:00",
            outcome: "escalated",
            chips: [],
            ask: "Cancel my plan",
            broke_reply: "",
            broke_turn: null,
            summary: "",
          },
        ],
      },
    });
    mount();
    expect(
      screen.getByText("Returned").closest(".MuiChip-root"),
    ).not.toBeNull();
    // The subtopic's bar reads its outcomes in the same words.
    expect(
      screen.getByRole("img", { name: /^Completed .*, Returned .*, Failed / }),
    ).toBeInTheDocument();
  });

  it("filters with a two-way switch that shows which is on", () => {
    mount();
    const all = screen.getByRole("button", { name: "All" });
    const bad = screen.getByRole("button", { name: "Ended badly" });
    expect(all).toHaveAttribute("aria-pressed", "true");
    expect(bad).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(bad);
    expect(bad).toHaveAttribute("aria-pressed", "true");
    expect(all).toHaveAttribute("aria-pressed", "false");
    expect(h.sessions).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ kind: "ended_badly" }),
    );
    // Choosing the one already on keeps it on.
    fireEvent.click(bad);
    expect(bad).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(all);
    expect(h.sessions).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ kind: "all" }),
    );
  });

  it("shows a conversation with no stored transcript as empty, with no retry", () => {
    h.transcript.mockReturnValue({
      isError: true,
      error: { statusCode: 404, message: "This conversation is not stored." },
      refetch: vi.fn(),
    });
    mount({ example: "u1" });
    const drawer = screen.getByRole("dialog", { name: "Conversation" });
    expect(
      within(drawer).getByText("No retained transcript"),
    ).toBeInTheDocument();
    expect(
      within(drawer).getByText("This conversation is not stored."),
    ).toBeInTheDocument();
    expect(within(drawer).queryByRole("button", { name: /Retry/ })).toBeNull();
    expect(within(drawer).queryByText("Conversation unavailable")).toBeNull();
  });

  it("keeps Retry for a conversation that failed to load", () => {
    const refetch = vi.fn();
    h.transcript.mockReturnValue({
      isError: true,
      error: { statusCode: 500 },
      refetch,
    });
    mount({ example: "u1" });
    const drawer = screen.getByRole("dialog", { name: "Conversation" });
    expect(
      within(drawer).getByText("Conversation unavailable"),
    ).toBeInTheDocument();
    fireEvent.click(within(drawer).getByRole("button", { name: /Retry/ }));
    expect(refetch).toHaveBeenCalled();
  });
});

describe("live topic scope controls", () => {
  it("shows the window as a time range and moves it", () => {
    mount();
    fireEvent.click(
      screen.getByRole("button", { name: "Time range: Past 14D" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Past 30D" }));
    const next = search();
    expect(Date.parse(next.get("end")) - Date.parse(next.get("start"))).toBe(
      30 * DAY,
    );
    expect(h.detail).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.objectContaining({
        start: next.get("start"),
        end: next.get("end"),
      }),
    );
  });

  it("drops the list's goal when the window moves, as it was set for the old one", () => {
    mount({ goal: 0.9 });
    expect(h.plan.mock.calls.at(-1)[0].goal).toBe(0.9);
    fireEvent.click(
      screen.getByRole("button", { name: "Time range: Past 14D" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Past 24h" }));
    expect(search().has("goal")).toBe(false);
    expect(h.plan.mock.calls.at(-1)[0].goal).toBeNull();
  });

  it("drops the list's goal when new filters apply", () => {
    mount({ goal: 0.9 });
    const props = h.filter.mock.calls.at(-1)[0];
    act(() => props.onApply([{ ...panelRow }]));
    expect(search().has("goal")).toBe(false);
    expect(h.plan.mock.calls.at(-1)[0].goal).toBeNull();
  });

  it("reads the server's goal for this window before the list's", () => {
    h.detail.mockReturnValue({ data: detail({ goal: 0.85 }) });
    mount({ goal: 0.9 });
    expect(h.plan.mock.calls.at(-1)[0].goal).toBe(0.85);
  });

  it("keeps the server's goal when the window moves", () => {
    h.detail.mockReturnValue({ data: detail({ goal: 0.85 }) });
    mount({ goal: 0.9 });
    fireEvent.click(
      screen.getByRole("button", { name: "Time range: Past 14D" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Past 24h" }));
    expect(search().has("goal")).toBe(false);
    expect(h.plan.mock.calls.at(-1)[0].goal).toBe(0.85);
  });

  it("names a window that matches no preset by its dates", () => {
    mount({ start: "2026-11-20T00:00:00.000Z" });
    expect(
      screen.getByRole("button", { name: "Time range: Nov 20 – Dec 2" }),
    ).toBeVisible();
  });

  it("applies new filters as an opaque selection", () => {
    mount();
    const props = h.filter.mock.calls.at(-1)[0];
    expect(props.rows).toEqual([]);
    expect(props.unit).toBe("sessions");
    act(() => props.onApply([{ ...panelRow }]));
    const next = search();
    expect(next.get("cohort")).toMatch(/^[a-f0-9]{32}$/);
    expect(screen.getByTestId("where").textContent).not.toContain(
      "private-filter",
    );
    expect(h.detail).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.objectContaining({
        cohort: next.get("cohort"),
        filters: [expect.objectContaining({ column_id: "tenant" })],
      }),
    );
    expect(screen.getByText("1 active filter")).toBeVisible();
    // The filter control stays mounted across the apply and shows the rows.
    expect(h.filterMounts).toBe(1);
    expect(h.filter.mock.calls.at(-1)[0].rows).toHaveLength(1);
    // With filters on, a saved whole-topic explanation is not offered.
    expect(screen.queryByRole("link", { name: "Why it dropped" })).toBeNull();
    expect(
      screen.getByRole("button", { name: "Explain this change" }),
    ).toBeVisible();
  });

  it("keeps the scope controls while the topic loads", () => {
    h.detail.mockReturnValue({ isLoading: true });
    mount();
    expect(
      screen.getByRole("button", { name: "Time range: Past 14D" }),
    ).toBeVisible();
    expect(h.filter).toHaveBeenCalled();
  });

  it("clears the selection when the filters are removed", () => {
    const store = createLiveCohorts("p1", "ws");
    const id = store.save([{ ...panelRow }]);
    mount({ store, cohort: id });
    const props = h.filter.mock.calls.at(-1)[0];
    expect(props.rows).toHaveLength(1);
    act(() => props.onApply([]));
    expect(search().has("cohort")).toBe(false);
    expect(h.detail).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.not.objectContaining({ cohort: expect.anything() }),
    );
  });
});
