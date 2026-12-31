import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, useLocation } from "react-router-dom";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { readHandoff } from "src/sections/projects/observeHandoff";
import { useErrorFeedStore } from "src/pages/dashboard/error-feed/store";
import { topicsKeys } from "../../api/topicsKeys";
import LiveInsights from "../LiveInsights";

// Every read answers from `reads.views[view]`; the "Show all pairs" read
// (grid: true) answers `reads.grid`. A disabled read has no data. With
// `reads.error` set, every read failed.
const reads = vi.hoisted(() => ({
  views: {},
  grid: null,
  calls: [],
  error: false,
  refetch: vi.fn(),
  // Whether an environment can replay a topic's cases (Simulate fix).
  simulateReady: true,
}));
vi.mock("../../topic/loop/useLoopSteps", () => ({
  useSimulateReady: () => reads.simulateReady,
}));
vi.mock("src/utils/copyToClipboard", () => ({
  copyToClipboard: vi.fn(async () => true),
}));
vi.mock("../liveApi", () => ({
  useLiveRead: (kind, params, enabled = true) => {
    reads.calls.push({ kind, params, enabled });
    let data;
    if (enabled) data = params.grid ? reads.grid : reads.views[params.view];
    return {
      data,
      isLoading: false,
      isError: Boolean(reads.error),
      error: reads.error || null,
      refetch: reads.refetch,
    };
  },
}));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { INSTANT_EVAL: "instant_eval" },
  useFeatureDenied: () => false,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
// Add to dashboard's write: what it was asked to add.
const widgets = vi.hoisted(() => ({ add: vi.fn() }));
vi.mock("src/sections/insights-hub/dashboardWidgetApi", () => ({
  WEEKLY_REVIEW: "Weekly AI review",
  addTopicsWidget: (...args) => widgets.add(...args),
}));
// Whether the workspace role may write (false: a Viewer).
const access = vi.hoisted(() => ({ canWrite: true }));
vi.mock("src/sections/projects/runPermission", async (importOriginal) => ({
  ...(await importOriginal()),
  useCanStartRuns: () => access.canWrite,
}));
// The project's releases the charts read: none unless a test sets them.
const releases = vi.hoisted(() => ({ list: [], asked: [] }));
vi.mock("src/sections/topics/why/releaseMarkers", async (importOriginal) => ({
  ...(await importOriginal()),
  useReleaseMarkers: (projectId, window) => {
    releases.asked.push({ projectId, window });
    return releases.list;
  },
}));

const theme = createTheme({ palette: palette("light"), typography });
const scope = {
  project_id: "p1",
  lens: "want",
  measure: "resolution_rate",
  start: "2026-12-07T00:00:00.000Z",
  end: "2026-12-14T00:00:00.000Z",
  filters: [{ column_id: "plan_tier" }],
  compare: "prev7",
};
const measure = {
  id: "resolution_rate",
  unit: "pct",
  higher_is_better: true,
};

function Where() {
  const location = useLocation();
  return <div data-testid="where">{location.pathname + location.search}</div>;
}

const setup = (view, { config, filters = scope.filters, sessionsOf } = {}) => {
  const client = new QueryClient();
  if (config) client.setQueryData(topicsKeys.config("p1"), config);
  const onOpen = vi.fn();
  const onView = vi.fn();
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/dashboard/insights/p1/topics"]}>
          <LiveInsights
            scope={{ ...scope, filters }}
            measure={measure}
            view={view}
            onView={onView}
            onOpen={onOpen}
            sessionsOf={sessionsOf}
          />
          <Where />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
  return { onOpen, onView };
};
const envelope = (view, patch) => ({
  view,
  lens: "want",
  title: "A view",
  scope_tag: "What users want",
  answer: null,
  state: "ok",
  note: null,
  sorting_note: null,
  items: [],
  extra: {},
  ...patch,
});
const lastParams = (view) =>
  reads.calls.filter((call) => call.params.view === view).at(-1).params;
const EMPTY = "No qualifying groups in this period.";
const CANT_DRAW = /could not be drawn for this grouping/;

beforeEach(() => {
  reads.views = {};
  reads.grid = null;
  reads.calls = [];
  reads.error = false;
  reads.simulateReady = true;
  reads.refetch.mockReset();
  access.canWrite = true;
  widgets.add.mockReset();
  releases.list = [];
  releases.asked = [];
  globalThis.sessionStorage?.clear();
});

describe("Explore view states", () => {
  it("says a view that failed to load could not be loaded and offers Retry", () => {
    reads.error = true;
    setup("spend");
    expect(screen.getByText("Could not load this view.")).toBeVisible();
    expect(screen.queryByText(CANT_DRAW)).toBeNull();
    expect(screen.queryByText(EMPTY)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(reads.refetch).toHaveBeenCalledTimes(1);
  });

  // The page's views do not read the Topics list, whose error says why. The
  // server's envelope as axios hands it on (src/utils/axios.js).
  it.each([
    [
      "These filters keep too many units to count. Narrow them or the dates.",
      false,
    ],
    ["These filters took too long to read. Narrow them and try again.", true],
  ])("says why the server can't read the filters: %s", (reason, again) => {
    reads.error = {
      status: false,
      type: "client_error",
      code: "filters_unreadable",
      detail: reason,
      message: reason,
      statusCode: 400,
    };
    setup("moved");
    expect(screen.getByText(reason)).toBeVisible();
    expect(screen.queryByText("Could not load this view.")).toBeNull();
    // The same filters are refused again, unless they ran out of time.
    expect(Boolean(screen.queryByRole("button", { name: "Retry" }))).toBe(
      again,
    );
  });

  it("says a failed view could not be drawn for the grouping, by its name, and offers Retry", () => {
    reads.views.spend = envelope("spend", {
      state: "cannot_draw",
      title: "Where the money goes",
    });
    setup("spend");
    expect(
      screen.getByText(
        "Where the money goes could not be drawn for this grouping.",
      ),
    ).toBeVisible();
    expect(screen.queryByText(EMPTY)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(reads.refetch).toHaveBeenCalledTimes(1);
  });

  it("keeps the server's reason when a view can't draw for one", () => {
    reads.views.trends = envelope("trends", {
      state: "cannot_draw",
      answer: { text: "No topic volume in these 14 days" },
    });
    setup("trends");
    expect(screen.getByText("No topic volume in these 14 days")).toBeVisible();
    expect(screen.queryByText(CANT_DRAW)).toBeNull();
    expect(screen.queryByText(EMPTY)).toBeNull();
  });

  it("says topics are still sorting instead of calling the view empty", () => {
    reads.views.fixfirst = envelope("fixfirst", { state: "sorting" });
    setup("fixfirst");
    expect(
      screen.getByText(/Topics are still sorting these sessions/),
    ).toBeVisible();
    expect(screen.queryByText(EMPTY)).toBeNull();
  });

  // A full-width view had no ⋯ and no way onto a dashboard.
  it("adds the view to Dashboards from its ⋯", async () => {
    widgets.add.mockResolvedValue({
      dashboard_name: "Weekly AI review",
      url: "/dashboard/dashboards/d1",
    });
    reads.views.spend = envelope("spend", { title: "Where the money goes" });
    setup("spend");
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Add to dashboard" }));
    await waitFor(() =>
      expect(widgets.add).toHaveBeenCalledWith({
        view: "explore:spend",
        projectId: "p1",
        params: { lens: "want", measure: "resolution_rate" },
      }),
    );
    const { enqueueSnackbar } = await import("notistack");
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Added to Dashboards › Weekly AI review: “Where the money goes”",
        expect.objectContaining({ variant: "success" }),
      ),
    );
  });

  // The server refuses a Viewer the add, so the ⋯ item says why instead.
  it("disables Add to dashboard in the ⋯ for a Viewer and says why", async () => {
    access.canWrite = false;
    reads.views.spend = envelope("spend", { title: "Where the money goes" });
    setup("spend");
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    const item = screen.getByRole("menuitem", { name: "Add to dashboard" });
    expect(item).toHaveAttribute("aria-disabled", "true");
    fireEvent.mouseOver(item);
    expect(
      await screen.findByText("Viewers can't add views to a dashboard."),
    ).toBeInTheDocument();
    fireEvent.click(item);
    expect(widgets.add).not.toHaveBeenCalled();
  });

  it("still calls an ok view with nothing in it empty, and shows the sorting footnote", () => {
    reads.views.moved = envelope("moved", {
      sorting_note: "2 topics still sorting are not counted yet",
    });
    setup("moved");
    expect(screen.getByText(EMPTY)).toBeVisible();
    expect(
      screen.getByText("2 topics still sorting are not counted yet"),
    ).toBeVisible();
  });
});

describe("What moved", () => {
  const items = [
    { kind: "start", topic_id: null, name: "Last week", value: 0.751 },
    {
      kind: "topic",
      topic_id: "cancel",
      name: "Cancel subscription",
      value: -2.5,
      parts: { rate: -2.5, volume: 0 },
      is_new: true,
      why: { cause: "New kind of request" },
    },
    {
      kind: "topic",
      topic_id: "refund",
      name: "Refund status",
      value: -2.1,
      parts: { rate: -2.0, volume: -0.1 },
      is_new: false,
      why: { cause: "Prompt v2.4" },
    },
    {
      kind: "topic",
      topic_id: "track",
      name: "Track an order",
      value: 0.1,
      parts: { rate: 0.1, volume: 0 },
      is_new: false,
    },
    {
      kind: "others",
      topic_id: null,
      name: "Others (2)",
      value: 0.2,
      children: ["track"],
      unlisted: 1,
    },
    { kind: "end", topic_id: null, name: "This week", value: 0.707 },
  ];
  const moved = envelope("moved", {
    title: "What moved this week",
    answer: { text: "Resolution ↓4.4 · Cancel subscription + Refund status" },
    items,
    extra: {
      mode: "compare",
      start: { label: "Last week", value: 0.751 },
      end: { label: "This week", value: 0.707 },
      step_unit: "points",
      higher_is_better: true,
    },
  });

  it("walks from last week's number to this week's in labelled contributions", () => {
    reads.views.moved = moved;
    setup("moved");
    expect(
      screen.getByText(
        "Contribution to the change (pp) · Last week 75.1% → This week 70.7%",
      ),
    ).toBeVisible();
    // A drop and a rise are told apart, and a new topic counts as volume.
    expect(
      screen.getByRole("button", { name: "Refund status: −2.1, worse" }),
    ).toBeVisible();
    expect(
      screen.getByRole("button", {
        name: "Cancel subscription: −2.5, more or fewer asked",
      }),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Others (2): +0.2, better" }),
    ).toBeVisible();
    expect(screen.getByText("Prompt v2.4")).toBeVisible();
    for (const label of ["Worse", "Better", "Volume"])
      expect(screen.getByText(label)).toBeVisible();
  });

  it("keeps folded topics inside Others until it is opened into steps", () => {
    reads.views.moved = moved;
    const { onOpen } = setup("moved");
    expect(
      screen.queryByRole("button", { name: /^Track an order/ }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Others \(2\)/ }));
    // Opened, the folded topic is a step of its own in the chart, and what
    // Others held beyond it stays as Everything else.
    expect(
      screen.getByRole("button", { name: /^Everything else \(1\): \+0\.1/ }),
    ).toBeVisible();
    fireEvent.click(
      screen.getByRole("button", { name: /^Track an order: \+0\.1/ }),
    );
    expect(onOpen).toHaveBeenCalledWith(
      expect.objectContaining({ topic_id: "track", lens: "want" }),
      undefined,
    );
    fireEvent.click(screen.getByRole("button", { name: /^Refund status/ }));
    expect(onOpen).toHaveBeenLastCalledWith(
      expect.objectContaining({ topic_id: "refund" }),
      undefined,
    );
    fireEvent.click(
      screen.getByRole("button", { name: /^Fold the 1 smaller change back/ }),
    );
    expect(
      screen.queryByRole("button", { name: /^Track an order/ }),
    ).toBeNull();
  });

  it("splits a step's change into how it was served and how many asked", async () => {
    reads.views.moved = moved;
    setup("moved");
    const refund = screen.getByRole("button", {
      name: "Refund status: −2.1, worse",
    });
    fireEvent.mouseOver(refund);
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("Got worse or better: −2.0");
    expect(tip).toHaveTextContent("Fewer people asked: −0.1");
    expect(tip).toHaveTextContent("Click to open Refund status");
  });

  it("draws the No problem found step without a topic to open", async () => {
    const np = {
      kind: "topic",
      topic_id: null,
      np: true,
      name: "No problem found",
      value: 3.6,
    };
    reads.views.moved = {
      ...moved,
      items: [...items.slice(0, 3), np, ...items.slice(3)],
    };
    const { onOpen } = setup("moved");
    expect(screen.getByLabelText(/^No problem found: \+3\.6/)).toBeVisible();
    expect(
      screen.queryByRole("button", { name: /^No problem found/ }),
    ).toBeNull();
    fireEvent.click(screen.getByLabelText(/^No problem found/));
    expect(onOpen).not.toHaveBeenCalled();
    fireEvent.mouseOver(screen.getByLabelText(/^No problem found/));
    await expect(
      screen.findByRole("tooltip", {}, { timeout: 300 }),
    ).rejects.toThrow();
    expect(screen.queryByText(/Click to open No problem found/)).toBeNull();
  });

  it("says a topic's share of the votes moved, not how many asked", async () => {
    // Only some sessions have a value of the measure.
    reads.views.moved = {
      ...moved,
      extra: { ...moved.extra, sessions: 5000, measured: 357 },
    };
    setup("moved");
    fireEvent.mouseOver(
      screen.getByRole("button", { name: "Refund status: −2.1, worse" }),
    );
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "Smaller share of the sessions with a value: −0.1",
    );
    expect(tip).not.toHaveTextContent("people asked");
  });

  it("lets the anchors pick what to compare with", () => {
    reads.views.moved = moved;
    const onPick = vi.fn();
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <LiveInsights
              scope={scope}
              measure={measure}
              view="moved"
              onView={vi.fn()}
              onOpen={vi.fn()}
              compare={{
                options: [
                  { id: "prev7", label: "Previous 7 days" },
                  { id: "none", label: "Off" },
                  {
                    id: "release:abc",
                    label: "Before v2.4",
                    count: "Released Dec 12",
                  },
                ],
                value: "prev7",
                onPick,
              }}
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: /^Last week: 75\.1%/ }));
    const menu = screen.getByRole("menu", { name: "Compare with" });
    expect(
      within(menu).getByText(
        "The left column is this number. Pick what to compare with.",
      ),
    ).toBeVisible();
    fireEvent.click(
      within(menu).getByRole("menuitem", { name: /^Before v2.4/ }),
    );
    expect(onPick).toHaveBeenCalledWith("release:abc");
  });

  // One that was there earlier, or that there is too little before to tell of.
  it("calls a step new only when its topic is", async () => {
    const [, cancel] = items;
    const back = { ...cancel, why: null, is_new: false, before: null };
    reads.views.moved = { ...moved, items: [items[0], back, items.at(-1)] };
    setup("moved");
    const step = screen.getByRole("button", {
      name: "Cancel subscription: −2.5, more or fewer asked",
    });
    expect(screen.queryByText("New")).toBeNull();
    fireEvent.mouseOver(step);
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "Nothing to compare with in the period before",
    );
    expect(tip).not.toHaveTextContent(/new kind of request|Got worse/);
  });

  it("diverges from the project average with no compare, as Down and Up", () => {
    reads.views.moved = envelope("moved", {
      title: "What pulls the number",
      items: [
        {
          kind: "start",
          topic_id: null,
          name: "Project average",
          value: 0.72,
        },
        { kind: "topic", topic_id: "a", name: "Refund status", value: -1.5 },
        { kind: "topic", topic_id: "b", name: "Track an order", value: 1.2 },
      ],
      extra: {
        mode: "pull",
        step_unit: "points",
        higher_is_better: true,
        start: { label: "Project average", value: 0.72 },
      },
    });
    setup("moved");
    expect(screen.getByText("Down")).toBeVisible();
    expect(screen.getByText("Up")).toBeVisible();
    expect(screen.queryByText("Worse")).toBeNull();
  });

  it("counts how often a falls-short topic happens as More and Less", () => {
    reads.views.moved = envelope("moved", {
      lens: "short",
      items: [
        { kind: "start", topic_id: null, name: "Last week", value: 4600 },
        {
          kind: "topic",
          topic_id: "a",
          name: "Refund still pending",
          value: 3622,
        },
        {
          kind: "topic",
          topic_id: "b",
          name: "Subscription still active",
          value: 591,
        },
        {
          kind: "topic",
          topic_id: "c",
          name: "Order change not saved",
          value: -15,
        },
        { kind: "end", topic_id: null, name: "This week", value: 8798 },
      ],
      extra: {
        mode: "count",
        step_unit: "count",
        higher_is_better: false,
        start: { label: "Last week", value: 4600 },
        end: { label: "This week", value: 8798 },
      },
    });
    setup("moved");
    // The design's how-often legend: a red step happens more, a green one
    // less.
    expect(screen.getByText("More").parentElement).toHaveAttribute(
      "title",
      "Happens more",
    );
    expect(screen.getByText("Less").parentElement).toHaveAttribute(
      "title",
      "Happens less",
    );
    expect(screen.queryByText("Worse")).toBeNull();
    expect(screen.queryByText("Better")).toBeNull();
    // Every sub-topic the server names is a step, the smallest too.
    expect(
      screen.getByRole("button", { name: /^Order change not saved/ }),
    ).toBeVisible();
  });

  // A dearer topic is as grey as a busier one, and was said to be "more or
  // fewer asking".
  it.each([
    ["compare", "Each bar is one topic's share of the change"],
    ["pull", "Each bar is how far one topic pulls the number from the average"],
  ])(
    "says that the grey steps of a cost are not tested (%s)",
    async (mode, how) => {
      reads.views.moved = envelope("moved", {
        title: "What moved",
        items: [
          { kind: "start", topic_id: null, name: "Before", value: 0.02 },
          { kind: "topic", topic_id: "a", name: "Refund status", value: 0.004 },
        ],
        extra: {
          mode,
          step_unit: "usd",
          higher_is_better: false,
          start: { label: "Before", value: 0.02 },
        },
      });
      setup("moved");
      expect(screen.getByText("Not tested").parentElement).toHaveAttribute(
        "title",
        "Not tested, so it may be chance",
      );
      for (const side of ["Worse", "Better", "Up", "Down", "Volume"])
        expect(screen.queryByText(side)).toBeNull();
      fireEvent.mouseOver(screen.getByRole("heading", { name: "What moved" }));
      const tip = await screen.findByRole("tooltip");
      expect(tip).toHaveTextContent(how);
      expect(tip).toHaveTextContent("Grey: not tested, so it may be chance.");
      expect(tip).not.toHaveTextContent(/Red was served worse|fewer asking/);
    },
  );

  it("keeps the colours' meaning in the hint of a rate", async () => {
    reads.views.moved = moved;
    setup("moved");
    expect(screen.queryByText("Not tested")).toBeNull();
    fireEvent.mouseOver(
      screen.getByRole("heading", { name: "What moved this week" }),
    );
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Red was served worse, green better, grey is more or fewer asking.",
    );
  });

  it("fades a topic where handing over is expected and says so", () => {
    reads.views.moved = envelope("moved", {
      ...moved,
      items: moved.items.map((item) =>
        item.topic_id === "refund" ? { ...item, expected_handoff: true } : item,
      ),
    });
    setup("moved");
    const refund = screen.getByRole("button", { name: /^Refund status/ });
    expect(within(refund).getByText("Expected here")).toBeVisible();
    // The whole step is faded (it lifts when hovered, as any step does).
    expect(refund).toHaveStyle({ opacity: "0.45" });
  });

  // The page's filters are on: as the design's Why links say under a
  // filter, a saved explanation opens worked out on every session.
  it("says a step's saved explanation opens unfiltered", () => {
    const why = {
      explanation_id: "e1",
      cause: "Prompt v2.4",
      confidence: "likely",
      clickable: true,
    };
    reads.views.moved = envelope("moved", {
      ...moved,
      items: moved.items.map((item) =>
        item.topic_id === "refund" ? { ...item, why } : item,
      ),
    });
    setup("moved");
    const cause = screen.getByTestId("why-moved-cause");
    expect(cause).toHaveTextContent("Prompt v2.4");
    expect(cause).toHaveAttribute(
      "title",
      "See why this changed: Prompt v2.4 · Likely. Opens the explanation for all sessions. Your filters are not applied there.",
    );
  });
});

describe("Trends", () => {
  const days = Array.from(
    { length: 14 },
    (_, i) => `2026-12-${String(i + 1).padStart(2, "0")}`,
  );
  it("draws one small chart per topic with its change badge", () => {
    reads.views.trends = envelope("trends", {
      items: [
        {
          topic_id: "cancel",
          name: "Cancel subscription",
          daily: [...Array(7).fill(0), ...Array(7).fill(1050)],
          this_week: 7369,
          last_week: 0,
          pct_change: null,
          is_new: true,
          kind: "new",
        },
        {
          topic_id: "return",
          name: "Return an item",
          daily: Array(14).fill(2800),
          this_week: 20265,
          last_week: 18939,
          pct_change: 0.07,
          is_new: false,
          kind: "grow",
        },
        {
          topic_id: "other",
          name: "Other",
          daily: Array(14).fill(900),
          this_week: 6216,
          last_week: 6410,
          pct_change: -0.03,
          is_new: false,
          kind: "steady",
        },
      ],
      extra: { row_lens: "want", days, starts_at: "2026-11-30T12:00:00Z" },
    });
    setup("trends");
    const growing = screen.getByRole("button", {
      name: "Return an item: 20,265 this week, ↑ 7%, Growing",
    });
    expect(growing).toBeVisible();
    // A bar is 24 hours from noon here, not the date's own.
    expect(
      within(growing)
        .getAllByTitle(/: 2,800$/)[0]
        .getAttribute("title"),
    ).toBe("Nov 30, 12:00 – Dec 1, 12:00 UTC: 2,800");
    // Steady topics fold away until Show all.
    expect(
      screen.queryByRole("button", { name: /^Other: 6,216 this week/ }),
    ).toBeNull();
    expect(screen.getByText("+1 more · steady")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Show all" }));
    // Steady is no change: its 3% takes a sign, not an arrow.
    expect(
      screen.getByRole("button", {
        name: "Other: 6,216 this week, −3%, Steady",
      }),
    ).toBeVisible();
    expect(
      screen.getByRole("button", {
        name: "Cancel subscription: 7,369 this week, New",
      }),
    ).toBeVisible();
    for (const label of ["Growing", "Steady", "Before"])
      expect(screen.getByText(label)).toBeVisible();
  });

  it("says which topics have too few sessions to judge", () => {
    const item = (id, name, last_week, this_week, kind) => ({
      topic_id: id,
      name,
      daily: [...Array(13).fill(0), this_week],
      this_week,
      last_week,
      pct_change: last_week ? this_week / last_week - 1 : null,
      is_new: false,
      kind,
    });
    reads.views.trends = envelope("trends", {
      items: [
        item("return", "Return an item", 60, 100, "grow"),
        item("promo", "Promo code", 40, 41, "steady"),
        item("prompts", "Prompts", 0, 18, "few"),
        item("code", "Code", 1, 4, "few"),
      ],
      extra: { row_lens: "want", days },
    });
    setup("trends");
    expect(
      screen.getByText("+3 more · steady or too few to judge"),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Show all" }));
    // The count before, not +300% of one session.
    for (const name of [
      "Prompts: 18 this week, 0 last week, Too few to judge",
      "Code: 4 this week, 1 last week, Too few to judge",
    ])
      expect(screen.getByRole("button", { name })).toBeVisible();
  });

  it("calls no topic steady beside a change of its own", () => {
    const item = (id, name, last_week, this_week) => ({
      topic_id: id,
      name,
      daily: [...Array(13).fill(0), this_week],
      this_week,
      last_week,
      pct_change: this_week / last_week - 1,
      is_new: false,
      kind: "steady",
    });
    // All sessions fell by 73%: none of these grew or is fading against them.
    reads.views.trends = envelope("trends", {
      items: [
        item("login", "Login and password", 12652, 5747),
        item("promo", "Promo code", 100, 97),
      ],
      extra: { row_lens: "want", days },
    });
    setup("trends");
    for (const name of [
      "Login and password: 5,747 this week, −55%",
      "Promo code: 97 this week, −3%, Steady",
    ])
      expect(screen.getByRole("button", { name })).toBeVisible();
  });
});

describe("Who is hit hardest", () => {
  const hurt = envelope("hurt", {
    title: "Who is hit hardest",
    answer: { text: "Prompt v2.4 in Refund status · 56% vs 92%" },
    note: "Checked 1 of 7 attributes",
    items: [
      {
        topic_id: "refund",
        name: "Refund status",
        property: { key: "prompt_version", label: "Prompt version" },
        v: "v2.4",
        v_label: "Prompt v2.4",
        value: 0.56,
        rest: 0.92,
        gap: -0.36,
        ratio: null,
        clear: true,
      },
    ],
    extra: {
      partial: true,
      row_lens: "want",
      locked_to: null,
      attribute_catalog: [
        { key: "prompt_version", label: "Prompt version" },
        { key: "plan_tier", label: "Plan tier" },
        { key: "channel", label: "Channel" },
      ],
      checked: ["prompt_version"],
      default_attributes: ["prompt_version", "plan_tier"],
    },
  });

  it("draws the group and the rest on one 0-100% scale with a Gap column", () => {
    reads.views.hurt = hurt;
    setup("hurt");
    expect(
      screen.getByText("Stopped after 1 of 7 attributes (time limit)"),
    ).toBeVisible();
    expect(screen.queryByText("Checked 1 of 7 attributes")).toBeNull();
    expect(screen.getByText("Gap")).toBeInTheDocument();
    expect(screen.getByText("0–100%")).toBeInTheDocument();
    const row = screen.getByRole("button", {
      name: "Refund status, Prompt v2.4: 56% vs 92% for the rest",
    });
    expect(within(row).getByText("−36")).toBeVisible();
    expect(
      within(row).getByTitle("Rest of the topic: 92%"),
    ).toBeInTheDocument();
    for (const label of ["Worst", "Group", "Others"])
      expect(screen.getByText(label)).toBeVisible();
  });

  it("signs the gap from the rates when lower is better", () => {
    // An error share: the worse group sits above the rest, and the server
    // still sends a negative gap.
    reads.views.hurt = envelope("hurt", {
      ...hurt,
      items: [
        {
          ...hurt.items[0],
          value: 0.3,
          rest: 0.18,
          gap: -0.12,
        },
      ],
    });
    setup("hurt");
    const row = screen.getByRole("button", {
      name: "Refund status, Prompt v2.4: 30% vs 18% for the rest",
    });
    expect(within(row).getByText("+12")).toBeVisible();
    expect(within(row).queryByText("−12")).toBeNull();
    expect(
      screen.getByTitle("Points above (+) or below (−) the rest of the topic"),
    ).toBeInTheDocument();
  });

  it("sends the picked attributes as one JSON list", () => {
    reads.views.hurt = hurt;
    setup("hurt");
    fireEvent.click(
      screen.getByRole("button", { name: "Attributes: 1 checked" }),
    );
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Channel" }));
    fireEvent.click(screen.getByRole("button", { name: "Compare these" }));
    expect(lastParams("hurt").attributes).toBe(
      JSON.stringify(["prompt_version", "channel"]),
    );
  });

  it("goes back to the server's default set without a list", async () => {
    reads.views.hurt = hurt;
    setup("hurt");
    const picker = { name: "Attributes: 1 checked" };
    fireEvent.click(screen.getByRole("button", picker));
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Channel" }));
    fireEvent.click(screen.getByRole("button", { name: "Compare these" }));
    expect(lastParams("hurt")).toHaveProperty("attributes");
    // The page is hidden from assistive tech until the menu has closed.
    fireEvent.click(await screen.findByRole("button", picker));
    fireEvent.click(screen.getByRole("button", { name: "Default" }));
    fireEvent.click(screen.getByRole("button", { name: "Compare these" }));
    expect(lastParams("hurt")).not.toHaveProperty("attributes");
  });

  it("reads every pair only when asked, beside the ranked rows", () => {
    reads.views.hurt = hurt;
    reads.grid = envelope("hurt", {
      items: hurt.items,
      extra: {
        grid: {
          mode: "gap",
          columns: [
            {
              key: "prompt_version",
              v: "v2.4",
              label: "v2.4",
              key_label: "Prompt version",
            },
          ],
          rows: [
            {
              topic_id: "refund",
              name: "Refund status",
              all: 0.61,
              quiet: false,
              cells: [{ value: 0.56, worse: true }],
            },
            {
              topic_id: "track",
              name: "Track an order",
              all: 0.86,
              quiet: true,
              cells: [{ value: 0.86, worse: false }],
            },
          ],
          quiet_count: 1,
        },
      },
    });
    setup("hurt");
    expect(reads.calls.some((c) => c.params.grid && c.enabled)).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Show all pairs" }));
    expect(reads.calls.some((c) => c.params.grid && c.enabled)).toBe(true);
    expect(
      screen.getByRole("columnheader", { name: "Prompt version · v2.4" }),
    ).toBeVisible();
    expect(screen.getByText("1 more topic: no big difference")).toBeVisible();
    expect(
      screen.getByRole("button", { name: /^Refund status, Prompt v2.4/ }),
    ).toBeVisible();
  });

  it("says a cell opens its group's sessions when it does", () => {
    const key = "prompt_version";
    reads.views.hurt = hurt;
    reads.grid = envelope("hurt", {
      items: hurt.items,
      extra: {
        grid: {
          mode: "gap",
          attributes: [{ key, kind: "enum", type: "attribute" }],
          columns: [
            { key, v: "v2.4", label: "v2.4", key_label: "Prompt version" },
          ],
          rows: [
            {
              topic_id: "refund",
              name: "Refund status",
              all: 0.61,
              quiet: false,
              cells: [{ value: 0.51, rest: 0.92, sessions: 9360, worse: true }],
            },
          ],
          quiet_count: 0,
        },
      },
    });
    const sessionsOf = vi.fn((t) => `/sessions?topic=want:${t.topic_id}`);
    setup("hurt", { sessionsOf });
    fireEvent.click(screen.getByRole("button", { name: "Show all pairs" }));
    const cell = screen.getByRole("button", {
      name: /^Refund status · Prompt version · v2\.4 · 51% vs 92%/,
    });
    expect(cell).toHaveAccessibleName(/Click to see these sessions$/);
    expect(cell).not.toHaveAccessibleName(/Click to open Refund status/);
  });

  it("says a cell opens the topic when its sessions can't be listed", () => {
    reads.views.hurt = hurt;
    reads.grid = envelope("hurt", {
      items: hurt.items,
      extra: {
        grid: {
          mode: "gap",
          columns: [
            {
              key: "prompt_version",
              v: "v2.4",
              label: "v2.4",
              key_label: "Prompt version",
            },
          ],
          rows: [
            {
              topic_id: "refund",
              name: "Refund status",
              all: 0.61,
              quiet: false,
              cells: [{ value: 0.51, rest: 0.92, sessions: 9360, worse: true }],
            },
          ],
          quiet_count: 0,
        },
      },
    });
    setup("hurt");
    fireEvent.click(screen.getByRole("button", { name: "Show all pairs" }));
    expect(
      screen.getByRole("button", { name: /51% vs 92%/ }),
    ).toHaveAccessibleName(/Click to open Refund status$/);
  });
});

describe("What to fix first: asking about a silent failure", () => {
  const items = [
    {
      topic_id: "promo",
      name: "Promo code not working",
      lost: 900,
      unresolved: 900,
      no_tool_escalated: 0,
      running_share: 0.4,
      chips: ["prompt", "silent_failure"],
      action: { id: "ask", label: "Ask these sessions" },
      sessions: 1200,
      ranked: true,
    },
    {
      topic_id: "refund",
      name: "Refund status",
      lost: 800,
      unresolved: 800,
      no_tool_escalated: 0,
      running_share: 0.75,
      chips: ["got_worse"],
      action: { id: "simulate_fix", label: "Simulate fix" },
      ranked: true,
    },
  ];

  it("asks about the topic failing with no error, from its row", () => {
    reads.views.fixfirst = envelope("fixfirst", {
      items,
      extra: { total_lost: 1700, top3_share: 1, not_ranked: [] },
    });
    setup("fixfirst", { filters: [] });
    const refundAsk = "Ask these sessions: Refund status";
    expect(screen.queryByRole("button", { name: refundAsk })).toBeNull();
    fireEvent.click(
      screen.getByRole("button", {
        name: "Ask these sessions: Promo code not working",
      }),
    );
    const where = new URL(
      screen.getByTestId("where").textContent,
      "http://app.test",
    );
    const seed = readHandoff(where.searchParams.get("seed"));
    expect(seed).toMatchObject({
      topic: { topicId: "promo", total: 1200 },
      back: { from: "From Explore: Fix first" },
    });
  });
});

describe("What to fix first", () => {
  it("heads its columns, marks the top 3 and leaves hand-offs unranked", () => {
    reads.views.fixfirst = envelope("fixfirst", {
      answer: { text: "Top 3 · 49% of 25.3k unresolved" },
      items: [
        {
          topic_id: "cancel",
          name: "Cancel subscription",
          lost: 5232,
          unresolved: 5232,
          no_tool_escalated: 0,
          running_share: 0.21,
          chips: ["new"],
          ranked: true,
        },
        {
          topic_id: "refund",
          name: "Refund status",
          lost: 3920,
          unresolved: 3920,
          no_tool_escalated: 0,
          running_share: 0.36,
          chips: ["got_worse"],
          ranked: true,
        },
        {
          topic_id: "address",
          name: "Change delivery address",
          lost: 3172,
          unresolved: 3001,
          no_tool_escalated: 171,
          running_share: 0.49,
          chips: ["no_tool"],
          ranked: true,
        },
        {
          topic_id: "track",
          name: "Track an order",
          lost: 2395,
          unresolved: 2395,
          no_tool_escalated: 0,
          running_share: 0.58,
          chips: ["always_low"],
          ranked: true,
        },
        {
          topic_id: "human",
          name: "Talk to a human",
          lost: 1105,
          unresolved: 1105,
          no_tool_escalated: 0,
          running_share: null,
          chips: ["always_low"],
          ranked: false,
        },
      ],
      extra: {
        total_lost: 25344,
        top3_share: 0.49,
        not_ranked: [{ topic_id: "human", name: "Talk to a human" }],
        other_lost: 0,
      },
    });
    const { onOpen } = setup("fixfirst");
    // The design words the total "unresolved" (explore.js:835-839) and
    // heads only the Cumulative column, over its own values: the heads keep
    // the rows' action column too.
    expect(screen.getByText("Cumulative")).toBeInTheDocument();
    expect(screen.queryByText("Lost")).toBeNull();
    const heads = screen.getByTestId("column-heads");
    expect(heads.children).toHaveLength(2);
    expect(
      screen.getByText("Top 3 · 49% of everything unresolved"),
    ).toBeVisible();
    expect(
      screen.getByText("Not ranked: Talk to a human (handoff expected)"),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", { name: /^Talk to a human/ }),
    ).toBeNull();
    const address = screen.getByRole("button", {
      name: /^Change delivery address: 3,172 unresolved/,
    });
    expect(within(address).getByText("No tool")).toBeVisible();
    expect(within(address).getByText("3.2k")).toBeVisible();
    const refund = screen.getByRole("button", { name: /^Refund status/ });
    // The red bar says it got worse; the chip would say it twice.
    expect(within(refund).queryByText("Got worse")).toBeNull();
    for (const label of ["Unresolved", "Worse", "Escalated with no tool"])
      expect(screen.getByText(label)).toBeVisible();
    fireEvent.click(refund);
    expect(onOpen).toHaveBeenCalledWith(
      expect.objectContaining({ topic_id: "refund" }),
      "fix",
    );
  });

  it("opens a row's unresolved sessions when the list can", () => {
    reads.views.fixfirst = envelope("fixfirst", {
      items: [
        {
          topic_id: "refund",
          name: "Refund status",
          lost: 3920,
          unresolved: 3920,
          no_tool_escalated: 0,
          running_share: 0.36,
          chips: [],
          ranked: true,
        },
      ],
    });
    const sessionsOf = vi.fn((t) => `/sessions?topic=want:${t.topic_id}`);
    const { onOpen } = setup("fixfirst", { sessionsOf });
    fireEvent.click(screen.getByRole("button", { name: /^Refund status: / }));
    expect(sessionsOf).toHaveBeenLastCalledWith(
      expect.objectContaining({ topic_id: "refund" }),
      { outcome: "unresolved" },
    );
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/sessions?topic=want:refund",
    );
    expect(onOpen).not.toHaveBeenCalled();
  });

  // The row counts escalations with no tool; the list it opens holds only
  // the sessions that ended unresolved, so the hover says how many.
  it("says a row's list leaves out its escalations with no tool", async () => {
    reads.views.fixfirst = envelope("fixfirst", {
      items: [
        {
          topic_id: "rx",
          name: "Prescription refill",
          lost: 124,
          unresolved: 14,
          no_tool_escalated: 110,
          running_share: 0.57,
          chips: ["no_tool"],
          ranked: true,
        },
      ],
    });
    const sessionsOf = vi.fn((t) => `/sessions?topic=want:${t.topic_id}`);
    setup("fixfirst", { sessionsOf });
    fireEvent.mouseOver(
      screen.getByRole("button", { name: /^Prescription refill: / }),
    );
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Click to see the 14 that ended unresolved; the 110 escalated with no tool are not in that list",
    );
  });

  it("says what lost counts and who is not ranked in the server's words", () => {
    const lostNote =
      "Unresolved here: ended unresolved, plus escalated where the agent has no tool";
    reads.views.fixfirst = envelope("fixfirst", {
      items: [
        {
          topic_id: "address",
          name: "Change delivery address",
          lost: 3172,
          unresolved: 3001,
          no_tool_escalated: 171,
          running_share: 1,
          chips: ["no_tool"],
          ranked: true,
        },
        {
          topic_id: "human",
          name: "Talk to a human",
          lost: 1105,
          unresolved: 1105,
          no_tool_escalated: 0,
          running_share: null,
          chips: ["always_low"],
          ranked: false,
        },
      ],
      extra: {
        total_lost: 3172,
        top3_share: 1,
        not_ranked: [{ topic_id: "human", name: "Talk to a human" }],
        not_ranked_note: "Not ranked: Talk to a human (hand-off expected)",
        lost_note: lostNote,
        other_lost: 0,
      },
    });
    setup("fixfirst");
    expect(screen.getByText(lostNote)).toBeVisible();
    expect(
      screen.getByText("Not ranked: Talk to a human (hand-off expected)"),
    ).toBeVisible();
    expect(screen.queryByText(/\(handoff expected\)/)).toBeNull();
    const address = screen.getByRole("button", {
      name: /^Change delivery address/,
    });
    expect(within(address).getByText("No tool")).toBeVisible();
  });
});

describe("Where the money goes", () => {
  it("shows the totals, short amounts and overspend", () => {
    reads.views.spend = envelope("spend", {
      items: [
        {
          topic_id: "track",
          name: "Track an order",
          session_share: 0.26,
          spend_share: 0.245,
          spend_usd: 1920.4,
          unserved_spend_usd: 120,
          overspend: false,
        },
        {
          topic_id: "address",
          name: "Change delivery address",
          session_share: 0.019,
          spend_share: 0.03,
          spend_usd: 228,
          unserved_spend_usd: 200,
          overspend: true,
        },
      ],
      extra: {
        spend_usd: 7840,
        unresolved_spend_usd: 1240,
        unresolved_share: 0.16,
        voice: false,
      },
    });
    setup("spend");
    expect(screen.getByText("$7.84k")).toBeVisible();
    expect(screen.getByText("$1.24k")).toBeVisible();
    expect(screen.getByText("16%")).toBeVisible();
    expect(screen.getByText("Spend share")).toBeInTheDocument();
    const track = screen.getByRole("button", { name: /^Track an order/ });
    expect(within(track).getByText("$1.92k")).toBeVisible();
    expect(screen.getByText("Overspend")).toBeVisible();
  });
});

describe("Struggles with few errors", () => {
  const silentItems = [
    {
      topic_id: "promo",
      name: "Promo code not working",
      error_rate: 0,
      signal_rate: 0.38,
      silent: true,
      expected: false,
    },
    {
      topic_id: "cancel",
      name: "Cancel subscription",
      error_rate: 0.22,
      signal_rate: 0.3,
      silent: false,
      expected: false,
    },
  ];
  const follows = (first, second) =>
    Boolean(
      first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING,
    );

  it("names the signals as the server does and draws errors beside them", () => {
    reads.views.silent = envelope("silent", {
      items: silentItems,
      extra: {
        signal: "reasked",
        avg_signal_rate: 0.12,
        signals: [
          { id: "reasked", label: "Re-asked" },
          { id: "corrected", label: "Corrected the agent" },
          { id: "left_mid", label: "Left mid-way" },
          { id: "asked_human", label: "Asked for a person" },
        ],
      },
    });
    setup("silent");
    expect(screen.getByText("Errors")).toBeInTheDocument();
    expect(screen.getByText("Average")).toBeVisible();
    const promo = screen.getByRole("button", {
      name: "Promo code not working: 38% re-asked, 0% with an error",
    });
    expect(within(promo).getByText("Few errors")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Signal: Re-asked" }));
    expect(screen.queryByRole("menuitem", { name: "Left early" })).toBeNull();
    fireEvent.click(screen.getByRole("menuitem", { name: "Left mid-way" }));
    expect(lastParams("silent").signal).toBe("left_mid");
  });

  // The expected row was hatched but drawn at full strength, unlike Spend.
  it("fades a topic where handing over is expected, as Spend does", () => {
    reads.views.silent = envelope("silent", {
      items: [
        ...silentItems,
        {
          topic_id: "human",
          name: "Talk to a human",
          error_rate: 0,
          signal_rate: 0.96,
          silent: false,
          expected: true,
        },
      ],
      extra: { signal: "asked_human", avg_signal_rate: 0.12 },
    });
    setup("silent", { filters: [] });
    const human = screen.getByRole("button", {
      name: /^Talk to a human: 96% [^,]+, 0% with an error$/,
    });
    expect(within(human).getByText("Expected here")).toBeVisible();
    const row = human.closest("[data-expected]");
    expect(row).toHaveStyle({ opacity: "0.45" });
    // Nothing to ask of it: a hand-off there is the right outcome.
    expect(
      screen.queryByRole("button", {
        name: "Ask these sessions: Talk to a human",
      }),
    ).toBeNull();
  });

  it("heads the topics after the quiet ones with the server's label", () => {
    reads.views.silent = envelope("silent", {
      items: silentItems,
      extra: {
        signal: "reasked",
        avg_signal_rate: 0.12,
        silent_count: 1,
        others_label: "Other topics",
      },
    });
    setup("silent");
    const promo = screen.getByRole("button", {
      name: /^Promo code not working: 38% re-asked, 0%/,
    });
    const divider = screen.getByText("Other topics");
    const cancel = screen.getByRole("button", {
      name: /^Cancel subscription: 30% re-asked, 22%/,
    });
    expect(divider).toBeVisible();
    expect(follows(promo, divider)).toBe(true);
    expect(follows(divider, cancel)).toBe(true);
  });

  it("asks about a quiet topic's sessions from its row", () => {
    reads.views.silent = envelope("silent", {
      items: silentItems,
      extra: { signal: "reasked", avg_signal_rate: 0.12 },
    });
    setup("silent", { filters: [] });
    fireEvent.click(
      screen.getByRole("button", {
        name: "Ask these sessions: Promo code not working",
      }),
    );
    const where = new URL(
      screen.getByTestId("where").textContent,
      "http://app.test",
    );
    expect(where.pathname).toBe("/dashboard/insights/p1/ask");
    const seed = readHandoff(where.searchParams.get("seed"));
    expect(seed).toMatchObject({
      unit: "sessions",
      topic: {
        lens: "want",
        topicId: "promo",
        name: "Promo code not working",
      },
      window: [scope.start, scope.end],
      writtenFrom: "resolution",
      back: { from: "From Explore: Silent failures" },
    });
    expect(seed.questions[0]).toEqual({
      question: "Was the request for “Promo code not working” resolved?",
      answerType: "yes_no",
    });
  });

  it("offers no topic Ask with filters applied", () => {
    reads.views.silent = envelope("silent", {
      items: silentItems,
      extra: { signal: "reasked" },
    });
    setup("silent");
    expect(
      screen.queryByRole("button", { name: /^Ask these sessions/ }),
    ).toBeNull();
  });

  it("draws no divider when no topic is quiet", () => {
    reads.views.silent = envelope("silent", {
      items: silentItems.map((item) => ({ ...item, silent: false })),
      extra: { signal: "reasked", silent_count: 0, others_label: null },
    });
    setup("silent");
    expect(
      screen.getByRole("button", {
        name: /^Cancel subscription: 30% re-asked, 22%/,
      }),
    ).toBeVisible();
    expect(screen.queryByText("Other topics")).toBeNull();
  });

  it("sends the error side to Error Feed and the signal to the topic", () => {
    reads.views.silent = envelope("silent", {
      items: silentItems,
      extra: { signal: "reasked", avg_signal_rate: 0.12, avg_error_rate: 0.05 },
    });
    const { onOpen } = setup("silent");
    // With no way into its sessions the signal opens the topic.
    fireEvent.click(
      screen.getByRole("button", {
        name: "Promo code not working: 38% re-asked. Open the topic",
      }),
    );
    expect(onOpen).toHaveBeenCalledWith(
      expect.objectContaining({ topic_id: "promo" }),
      undefined,
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: "Promo code not working: 0% with an error. Open Error Feed",
      }),
    );
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/error-feed",
    );
    // On the project, over the page's 7 days (it opened on its own last
    // 30 days before).
    const feed = useErrorFeedStore.getState();
    expect(feed.selectedProject).toBe("p1");
    expect(feed.timeRange).toBe("7");
  });

  it("says when its rows come from the other grouping, and links a quiet topic there", () => {
    const onLens = vi.fn();
    reads.views.silent = envelope("silent", {
      items: silentItems,
      extra: {
        signal: "reasked",
        avg_signal_rate: 0.12,
        borrowed_from_lens: "short",
        requested_lens: "want",
        see_topic: {
          lens: "short",
          lens_name: "Where AI falls short",
          topic_id: "loop",
          name: "Repeated the same answer",
          signal: "corrected",
          signal_label: "Corrected the agent",
          rate: 0.31,
        },
      },
    });
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <LiveInsights
              scope={scope}
              measure={measure}
              view="silent"
              onView={vi.fn()}
              onOpen={vi.fn()}
              onLens={onLens}
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    expect(
      screen.getByText(
        "Nothing fails quietly in What users want, so these rows are from Where AI falls short.",
      ),
    ).toBeVisible();
    fireEvent.click(
      screen.getByRole("button", { name: "See Repeated the same answer →" }),
    );
    expect(onLens).toHaveBeenCalledWith("short");
  });

  it("switches the signal when the quiet topic is in this grouping under another", () => {
    const onLens = vi.fn();
    reads.views.silent = envelope("silent", {
      items: silentItems,
      extra: {
        signal: "left_mid",
        avg_signal_rate: 0.12,
        requested_lens: "want",
        see_topic: {
          lens: "want",
          lens_name: "What users want",
          topic_id: "promo",
          name: "Promo code not working",
          signal: "corrected",
          signal_label: "Corrected the agent",
          rate: 0.18,
        },
      },
    });
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <LiveInsights
              scope={scope}
              measure={measure}
              view="silent"
              onView={vi.fn()}
              onOpen={vi.fn()}
              onLens={onLens}
              lensNames={{
                want: "What users want",
                short: "Where AI falls short",
              }}
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "See Promo code not working →" }),
    );
    // Same grouping: only the signal changes, and the card reads it again.
    expect(onLens).not.toHaveBeenCalled();
    const last = reads.calls.filter((call) => call.params.view === "silent");
    expect(last.at(-1).params.signal).toBe("corrected");
  });

  it("opens a signal's sessions in Sessions when the list can", () => {
    reads.views.silent = envelope("silent", {
      items: silentItems,
      extra: { signal: "reasked", avg_signal_rate: 0.12, row_lens: "want" },
    });
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <LiveInsights
              scope={scope}
              measure={measure}
              view="silent"
              onView={vi.fn()}
              onOpen={vi.fn()}
              units={{ one: "session", many: "sessions" }}
              sessionsOf={(item) =>
                `/sessions?topic=${item.lens}:${item.topic_id}`
              }
            />
            <Where />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: "Promo code not working: 38% re-asked. Open its sessions",
      }),
    );
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/sessions?topic=want:promo",
    );
  });

  it("opens only the sessions that showed the signal", () => {
    reads.views.silent = envelope("silent", {
      items: silentItems,
      extra: { signal: "reasked", avg_signal_rate: 0.12, row_lens: "want" },
    });
    const sessionsOf = vi.fn(() => "/sessions");
    setup("silent", { sessionsOf });
    expect(sessionsOf).toHaveBeenCalledWith(
      expect.objectContaining({ topic_id: "promo", lens: "want" }),
      { signal: "reasked" },
    );
  });
});

describe("Evals vs users", () => {
  const empty = envelope("evals", {
    title: "Evals vs users",
    state: "cannot_draw",
    answer: { text: "No evals score these sessions" },
    note: "Add an eval in Evals to compare it with users.",
    extra: { evals: [] },
  });

  it("offers Create eval and Ask these sessions when no eval scores them", () => {
    reads.views.evals = empty;
    setup("evals", { filters: [] });
    expect(
      screen.getByText("Add an eval in Evals to compare it with users."),
    ).toBeVisible();
    expect(screen.queryByText(CANT_DRAW)).toBeNull();
    expect(
      screen.getByRole("button", { name: "Ask these sessions" }),
    ).toBeVisible();
    // With no topic to open, it says where it goes.
    const create = screen.getByRole("button", { name: "Create eval" });
    expect(create).toHaveAttribute(
      "title",
      "Opens Evals, where an eval is created for this project",
    );
    fireEvent.click(create);
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/evaluations",
    );
  });

  // Before the view loads the topic to ask about is not known: a click then
  // asked about every session instead.
  it("keeps Ask these sessions off until the view has loaded", () => {
    reads.views.evals = undefined;
    setup("evals", { filters: [] });
    expect(
      screen.getByRole("button", { name: "Ask these sessions" }),
    ).toBeDisabled();
  });

  it("hands this window to Ask when no filters are applied", () => {
    reads.views.evals = empty;
    setup("evals", { config: { unit: "traces" }, filters: [] });
    const ask = screen.getByRole("button", { name: "Ask these sessions" });
    fireEvent.click(ask);
    const where = new URL(
      screen.getByTestId("where").textContent,
      "http://app.test",
    );
    expect(where.pathname).toBe("/dashboard/insights/p1/ask");
    const seed = readHandoff(where.searchParams.get("seed"));
    expect(seed).toMatchObject({
      unit: "traces",
      filters: [],
      dateOption: "Custom",
      window: [scope.start, scope.end],
      source: "Topics",
      back: { href: "/dashboard/insights/p1/topics" },
    });
    expect(seed.questions[0].answerType).toBe("yes_no");
  });

  it("asks about the topic the eval misses most", () => {
    reads.views.evals = envelope("evals", {
      title: "Evals vs users",
      items: [
        {
          topic_id: "refund",
          name: "Refund status",
          gap: 0.3,
          eval_rate: 0.9,
          outcome_rate: 0.6,
        },
      ],
      extra: { evals: [] },
    });
    setup("evals", { filters: [] });
    fireEvent.click(screen.getByRole("button", { name: "Ask these sessions" }));
    const where = new URL(
      screen.getByTestId("where").textContent,
      "http://app.test",
    );
    const seed = readHandoff(where.searchParams.get("seed"));
    expect(seed).toMatchObject({
      topic: { topicId: "refund", name: "Refund status" },
      back: { from: "From Explore: Evals vs users" },
    });
  });

  it("opens Create eval on the topic the eval misses most, as step 1 of its plan", () => {
    reads.views.evals = envelope("evals", {
      title: "Evals vs users",
      items: [
        {
          topic_id: "refund",
          name: "Refund status",
          gap: 0.3,
          eval_rate: 0.9,
          outcome_rate: 0.6,
        },
      ],
      extra: { evals: [] },
    });
    const { onOpen } = setup("evals", { filters: [] });
    fireEvent.click(screen.getByRole("button", { name: "Create eval" }));
    expect(onOpen).toHaveBeenLastCalledWith(
      expect.objectContaining({ topic_id: "refund" }),
      "eval",
    );
  });

  it("keeps a cohort's filter values out of storage by not offering Ask", () => {
    // Ask's hand-off lives in session storage, where cohort filter values
    // never go; dropping them instead would widen the question.
    reads.views.evals = empty;
    setup("evals");
    expect(
      screen.queryByRole("button", { name: "Ask these sessions" }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Create eval" }));
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/evaluations",
    );
    const storage = globalThis.sessionStorage;
    const stored = Array.from({ length: storage?.length ?? 0 }, (_, i) =>
      storage.getItem(storage.key(i)),
    );
    expect(stored.some((raw) => raw?.includes("plan_tier"))).toBe(false);
  });

  it("keeps the outcome and eval rates beside the lead topic", () => {
    reads.views.evals = envelope("evals", {
      items: [
        {
          topic_id: "refund",
          name: "Refund status",
          eval_rate: 0.89,
          outcome_rate: 0.61,
          gap: 0.28,
        },
      ],
      extra: {
        eval_id: "e1",
        evals: [{ id: "e1", label: "Task completion" }],
      },
    });
    setup("evals");
    expect(
      screen.getByText("Resolved 61% · Task completion 89%"),
    ).toBeVisible();
    // A topic with no daily readings says so instead of an empty chart.
    expect(screen.getByText("No daily readings in this window.")).toBeVisible();
  });
});

// Users (solid) against the eval (dashed) for 14 days, the pink wedge where
// the eval missed it, the other misses as tiles and the rest folded.
describe("Evals vs users, drawn", () => {
  const DAYS = Array.from(
    { length: 14 },
    (_, i) => `2026-12-${String(i + 1).padStart(2, "0")}`,
  );
  // Users fall from 90% to 60% on day 8; the eval stays at 90%.
  const dropped = DAYS.map((date, i) => ({
    date,
    outcome: i < 7 ? 0.9 : 0.6,
    eval: 0.9,
  }));
  const steady = DAYS.map((date) => ({ date, outcome: 0.8, eval: 0.82 }));
  const topic = (id, name, chip, series = steady) => ({
    topic_id: id,
    name,
    chip,
    eval_rate: 0.9,
    outcome_rate: 0.6,
    gap: 0.3,
    sessions: 100,
    series,
  });
  const drawn = (items, more = {}) => {
    reads.views.evals = envelope("evals", {
      items,
      extra: {
        eval_id: "e1",
        evals: [{ id: "e1", label: "Task completion", default: true }],
        ...more,
      },
    });
    return setup("evals");
  };
  // Prompt v2.4 lands late on Dec 7, the day before users drop.
  const RELEASE = {
    id: "r1",
    name: "Prompt v2.4",
    t: Date.parse("2026-12-07T23:59:00Z"),
  };

  it("draws each release and the eval's change as labelled lines", () => {
    releases.list = [RELEASE];
    drawn([topic("refund", "Refund status", "eval_missed", dropped)], {
      eval_changed: { label: "Tone v4", at: "2026-12-03T10:00:00Z" },
    });
    expect(releases.asked.at(-1)).toEqual({
      projectId: "p1",
      window: {
        start: "2026-12-01T00:00:00.000Z",
        end: "2026-12-15T00:00:00.000Z",
      },
    });
    expect(screen.getByTestId("eval-release-line")).toBeInTheDocument();
    expect(screen.getByTestId("eval-version-line")).toBeInTheDocument();
    expect(
      screen.getAllByTestId("eval-mark-label").map((el) => el.textContent),
    ).toEqual(["Tone v4 · eval changed", "Prompt v2.4 · Dec 7"]);
    expect(
      screen.getByRole("button", {
        name:
          "Open Refund status: Resolved 60% · Task completion 90%. Releases: " +
          "Prompt v2.4 on Dec 7. Eval changed: Tone v4 on Dec 3",
      }),
    ).toBeInTheDocument();
  });

  it("counts as missed only the gap a release opened", () => {
    // The eval sat 12 points over users before Prompt v2.4; after it users
    // fall 6 points more: a gap the eval always had, not one it missed.
    const kept = DAYS.map((date, i) => ({
      date,
      outcome: i < 7 ? 0.8 : 0.74,
      eval: 0.92,
    }));
    releases.list = [RELEASE];
    drawn([topic("refund", "Refund status", "eval_missed", kept)]);
    expect(screen.queryByTestId("eval-missed-wedge")).toBeNull();
  });

  it("draws no lines with no release or eval change on its days", () => {
    drawn([topic("refund", "Refund status", "eval_missed", dropped)]);
    expect(screen.queryByTestId("eval-release-line")).toBeNull();
    expect(screen.queryByTestId("eval-version-line")).toBeNull();
    expect(screen.queryByTestId("eval-mark-label")).toBeNull();
  });

  it("draws the lead's two lines with the wedge where the eval missed", () => {
    const { onOpen } = drawn([
      topic("refund", "Refund status", "eval_missed", dropped),
      topic("billing", "Billing", null),
    ]);
    expect(screen.getByText("Eval missed this")).toBeVisible();
    expect(screen.getByText("Missed")).toBeVisible();
    // Days 8–14: the eval 30 points over users.
    expect(screen.getAllByTestId("eval-missed-wedge")).toHaveLength(1);
    fireEvent.click(
      screen.getByRole("button", {
        name: "Open Refund status: Resolved 60% · Task completion 90%",
      }),
    );
    expect(onOpen).toHaveBeenCalledWith(
      expect.objectContaining({ topic_id: "refund", lens: "want" }),
      undefined,
    );
  });

  it("draws no wedge and no Missed key when the eval tracks users", () => {
    drawn([topic("billing", "Billing", null)]);
    expect(screen.queryByTestId("eval-missed-wedge")).toBeNull();
    expect(screen.queryByText("Missed")).toBeNull();
    expect(screen.getByText("Resolved")).toBeVisible();
    expect(screen.getByText("Eval")).toBeVisible();
  });

  it("shows the other misses as tiles, one marked, and folds the rest", () => {
    drawn([
      topic("refund", "Refund status", "eval_missed", dropped),
      topic("cancel", "Cancel order", "eval_missed", dropped),
      topic("address", "Change address", "eval_missed", dropped),
      topic("billing", "Billing", null),
      topic("tone", "Rude replies", "both_low"),
      topic("human", "Talk to a person", "handoff_expected"),
    ]);
    const tile = (name) =>
      screen.getByRole("button", { name: new RegExp(`^Open ${name}:`) });
    expect(tile("Cancel order")).toHaveAttribute("data-tone", "marked");
    expect(tile("Change address")).toHaveAttribute("data-tone", "muted");
    expect(screen.queryByRole("button", { name: /^Open Billing:/ })).toBeNull();
    expect(screen.getByText("3 more · eval tracks users")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Show" }));
    expect(tile("Billing")).toBeInTheDocument();
    expect(screen.getByText("Both low")).toBeInTheDocument();
    expect(screen.getByText("Hand-off expected")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show fewer" }));
    expect(screen.queryByRole("button", { name: /^Open Billing:/ })).toBeNull();
  });

  it("names the eval on every tile as the lead does", () => {
    drawn([
      topic("refund", "Refund status", "eval_missed", dropped),
      topic("cancel", "Cancel order", "eval_missed", dropped),
    ]);
    const tile = screen.getByRole("button", { name: /^Open Cancel order:/ });
    expect(
      within(tile).getByText("Resolved 60% · Task completion 90%"),
    ).toBeVisible();
    expect(within(tile).queryByText(/· Eval \d/)).toBeNull();
  });

  it("reads out the day under the pointer on the lead chart", async () => {
    drawn([topic("refund", "Refund status", "eval_missed", dropped)]);
    const chart = screen.getByTestId("eval-lines-chart");
    chart.getBoundingClientRect = () => ({ left: 0, top: 0, width: 130 });
    expect(screen.queryByTestId("eval-day-readout")).toBeNull();
    // 13 gaps over 130 px: x 70 is the 8th day, after users dropped.
    fireEvent.mouseMove(chart, { clientX: 70 });
    const readout = await screen.findByTestId("eval-day-readout");
    expect(readout).toHaveTextContent("Dec 8");
    expect(readout).toHaveTextContent("Resolved 60%");
    expect(readout).toHaveTextContent("Task completion 90%");
    expect(screen.getByTestId("eval-day-guide")).toBeInTheDocument();
    fireEvent.mouseMove(chart, { clientX: 0 });
    await waitFor(() =>
      expect(screen.getByTestId("eval-day-readout")).toHaveTextContent(
        "Resolved 90%",
      ),
    );
    fireEvent.mouseLeave(chart);
    expect(screen.queryByTestId("eval-day-guide")).toBeNull();
    await waitFor(() =>
      expect(screen.queryByTestId("eval-day-readout")).toBeNull(),
    );
  });

  it("draws a dot for a day with a reading but no neighbour", () => {
    // Under a filter only days 3 and 9 have sessions.
    const sparse = DAYS.map((date, i) => ({
      date,
      outcome: i === 3 || i === 9 ? 0.5 : null,
      eval: i === 3 || i === 9 ? 0.8 : null,
    }));
    drawn([topic("refund", "Refund status", "eval_missed", sparse)]);
    // Two days, each a dot for users and one for the eval.
    expect(screen.getAllByTestId("eval-day-dot")).toHaveLength(4);
    expect(screen.queryByText("No daily readings in this window.")).toBeNull();
  });
});

describe("A filter that keeps no session", () => {
  it.each(["fixfirst", "evals", "silent", "spend"])(
    "%s says so instead of failing to draw",
    (view) => {
      reads.views[view] = envelope(view, {
        note: "No sessions match these filters",
        items: [],
      });
      setup(view);
      expect(screen.getByText("No sessions match these filters")).toBeVisible();
      expect(screen.queryByText(/could not be drawn/)).toBeNull();
      expect(
        screen.queryByText("No qualifying groups in this period."),
      ).toBeNull();
    },
  );
});

describe("The card's frame", () => {
  it("says how to read the card, its scope and its week on the title, with the scope as a tag", async () => {
    reads.views.fixfirst = envelope("fixfirst", {
      title: "What to fix first",
      scope_tag: "What users want · Unresolved",
      items: [],
    });
    const { onView } = setup("fixfirst");
    expect(screen.getByTestId("explore-scope")).toHaveTextContent(
      "What users want · Unresolved",
    );
    fireEvent.mouseOver(
      screen.getByRole("heading", { name: "What to fix first" }),
    );
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(/^Topics ranked by what they did not serve/);
    expect(tip).toHaveTextContent(
      "What users want · Unresolved · Dec 7 – Dec 14",
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Back to Outcome bars" }),
    );
    expect(onView).toHaveBeenCalledWith("bars");
  });
});

// Each row of Who is hit hardest: its hover, its report and its attributes.
describe("Who is hit hardest, row by row", () => {
  const item = {
    topic_id: "refund",
    name: "Refund status",
    property: { key: "prompt_version", label: "Prompt version" },
    v: "v2.4",
    v_label: "Prompt v2.4",
    value: 0.55,
    rest: 0.91,
    gap: -0.36,
    clear: true,
    sessions: 3800,
    topic_sessions: 12480,
    ci95: [0.53, 0.57],
    about_more: 1368,
  };
  const hurt = envelope("hurt", {
    title: "Who is hit hardest",
    items: [item],
    extra: {
      row_lens: "want",
      locked_to: null,
      attribute_catalog: [
        { key: "prompt_version", label: "Prompt version" },
        { key: "plan_tier", label: "Plan tier" },
        { key: "channel", label: "Channel" },
      ],
      checked: ["prompt_version"],
      default_attributes: ["prompt_version"],
    },
  });

  it("says on hover how many it holds, its range and what closing the gap would mean", async () => {
    reads.views.hurt = hurt;
    setup("hurt");
    fireEvent.mouseOver(
      screen.getByRole("button", {
        name: "Refund status, Prompt v2.4: 55% vs 91% for the rest",
      }),
    );
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("3,800 sessions · 30% of the topic");
    expect(tip).toHaveTextContent("95% range: 53%–57%");
    expect(tip).toHaveTextContent(
      "About 1,368 more not resolved than if it matched the rest",
    );
    expect(tip).toHaveTextContent("Click to open Refund status");
    // Every one of them has a value of the measure.
    expect(tip).not.toHaveTextContent("with a value");
  });

  it("says on hover how many the rate is over where few have a value", async () => {
    reads.views.hurt = { ...hurt, items: [{ ...item, measured: 120 }] };
    setup("hurt");
    fireEvent.mouseOver(
      screen.getByRole("button", {
        name: "Refund status, Prompt v2.4: 55% vs 91% for the rest",
      }),
    );
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("3,800 sessions · 30% of the topic");
    expect(tip).toHaveTextContent("120 with a value");
  });

  it("opens the group's sessions in its topic when the list can", () => {
    reads.views.hurt = hurt;
    const sessionsOf = vi.fn((t) => `/sessions?topic=${t.lens}:${t.topic_id}`);
    setup("hurt", { sessionsOf });
    const row = screen.getByRole("button", {
      name: "Refund status, Prompt v2.4: 55% vs 91% for the rest",
    });
    fireEvent.click(row);
    expect(sessionsOf).toHaveBeenLastCalledWith(
      expect.objectContaining({ topic_id: "refund", lens: "want" }),
      { attrs: { prompt_version: "v2.4" } },
    );
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/sessions?topic=want:refund",
    );
  });

  it("opens the topic for a group that is a range", () => {
    reads.views.hurt = envelope("hurt", {
      ...hurt,
      items: [{ ...item, cut: { lo: 1.2, hi: null }, v: "q4" }],
    });
    const sessionsOf = vi.fn(() => "/sessions");
    const { onOpen } = setup("hurt", { sessionsOf });
    fireEvent.click(
      screen.getByRole("button", {
        name: "Refund status, Prompt v2.4: 55% vs 91% for the rest",
      }),
    );
    expect(onOpen).toHaveBeenCalledWith(
      expect.objectContaining({ topic_id: "refund" }),
      undefined,
    );
  });

  it("starts a report asking why the topic is worse for the group", () => {
    reads.views.hurt = hurt;
    const onOpen = vi.fn();
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <LiveInsights
              scope={scope}
              measure={measure}
              view="hurt"
              onView={vi.fn()}
              onOpen={onOpen}
              canReport
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: "Explain in Insights: why is Refund status worse on Prompt v2.4",
      }),
    );
    expect(onOpen).toHaveBeenCalledWith(
      expect.objectContaining({ topic_id: "refund", lens: "want" }),
      "report",
      null,
      { question: "Why is “Refund status” worse on Prompt v2.4?" },
    );
  });

  it("checks every attribute with All, and finds one by name", () => {
    reads.views.hurt = hurt;
    setup("hurt");
    fireEvent.click(
      screen.getByRole("button", { name: "Attributes: 1 checked" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "All" }));
    expect(screen.getByText("3 of 3 checked")).toBeVisible();
    fireEvent.change(
      screen.getByRole("textbox", { name: "Search attributes" }),
      {
        target: { value: "plan" },
      },
    );
    // The search keeps only the attributes whose name matches.
    expect(
      screen.getByRole("menuitemcheckbox", { name: "Plan tier" }),
    ).toBeVisible();
    expect(
      screen.queryByRole("menuitemcheckbox", { name: "Channel" }),
    ).toBeNull();
  });

  it("shows each attribute's values and coverage beside its name", () => {
    reads.views.hurt = envelope("hurt", {
      ...hurt,
      extra: {
        ...hurt.extra,
        attribute_catalog: [
          {
            key: "prompt_version",
            label: "Prompt version",
            distinct: 3,
            coverage: 0.84,
          },
          { key: "plan_tier", label: "Plan tier", distinct: 1, coverage: null },
        ],
      },
    });
    setup("hurt");
    fireEvent.click(
      screen.getByRole("button", { name: "Attributes: 1 checked" }),
    );
    expect(screen.getByText("3 values · 84%")).toBeVisible();
    expect(screen.getByText("1 value")).toBeVisible();
  });

  it("checks only Split by's attribute while it is on, with a way back to all", () => {
    reads.views.hurt = envelope("hurt", {
      ...hurt,
      title: "Who is hit · by Prompt version",
      extra: { ...hurt.extra, locked_to: "prompt_version" },
    });
    const onSplit = vi.fn();
    const split = {
      key: "prompt_version",
      type: "attribute",
      value_type: "string",
    };
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <LiveInsights
              scope={scope}
              measure={measure}
              view="hurt"
              onView={vi.fn()}
              onOpen={vi.fn()}
              split={split}
              onSplit={onSplit}
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    expect(lastParams("hurt").split).toBe(JSON.stringify(split));
    expect(
      screen.getByRole("heading", { name: "Who is hit · by Prompt version" }),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Attributes:/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "All attributes" }));
    expect(onSplit).toHaveBeenCalledWith(null);
  });

  it("shows how often in every pair and the ratio only where a group is worse, and opens the topic", () => {
    reads.views.hurt = envelope("hurt", {
      ...hurt,
      extra: { ...hurt.extra, row_lens: "short" },
    });
    // On falls short the grid reads how often; a worse group, how many times.
    reads.grid = envelope("hurt", {
      extra: {
        grid: {
          mode: "ratio",
          columns: [
            { key: "model", v: "a", label: "a", key_label: "Model" },
            { key: "model", v: "b", label: "b", key_label: "Model" },
          ],
          rows: [
            {
              topic_id: "loop",
              name: "Repeated the same answer",
              all: 0.04,
              quiet: false,
              cells: [
                {
                  value: 0.12,
                  ratio: 4.1,
                  worse: true,
                  sev: 0.8,
                  sessions: 400,
                  rest: null,
                  rest_rate: 0.03,
                },
                {
                  value: 0.02,
                  ratio: 0.5,
                  worse: false,
                  sessions: 900,
                  rest: null,
                  rest_rate: 0.05,
                },
              ],
            },
          ],
          quiet_count: 0,
        },
      },
    });
    const { onOpen } = setup("hurt");
    fireEvent.click(screen.getByRole("button", { name: "Show all pairs" }));
    // The worse cell reads the ratio, the other one its rate.
    expect(screen.getByText("4.1x")).toBeVisible();
    expect(screen.getByText("2.0%")).toBeVisible();
    expect(screen.queryByText("0.5x")).toBeNull();
    // Each cell compares against the rate outside its group.
    expect(
      screen.getByRole("button", { name: /12\.0% vs 3\.0% for the rest/ }),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: /2\.0% vs 5\.0% for the rest/ }),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", { name: /vs – for the rest/ }),
    ).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Repeated the same answer" }),
    );
    // The topic's name opens it.
    expect(onOpen).toHaveBeenCalledWith(
      expect.objectContaining({ topic_id: "loop" }),
      undefined,
    );
  });
});

// Each Fix first row's one action, by its kind of fix, and the Others row.
describe("What to fix first, by the kind of fix", () => {
  const row = (patch) => ({
    lost: 100,
    unresolved: 100,
    no_tool_escalated: 0,
    running_share: 0.5,
    sessions: 400,
    ranked: true,
    ...patch,
  });

  it("offers the one action each kind of fix calls for", async () => {
    reads.views.fixfirst = envelope("fixfirst", {
      items: [
        row({
          topic_id: "refund",
          name: "Refund status",
          chips: ["got_worse"],
          action: { id: "simulate_fix", label: "Simulate fix" },
        }),
        row({
          topic_id: "address",
          name: "Change delivery address",
          chips: ["no_tool"],
          action: { id: "copy_request", label: "Copy feature request" },
        }),
        row({
          topic_id: "cancel",
          name: "Cancel subscription",
          chips: ["new"],
          action: { id: "open_topic", label: "Open topic" },
        }),
        row({
          topic_id: "track",
          name: "Track an order",
          chips: ["always_low"],
          action: { id: "open_topic", label: "Open topic" },
        }),
      ],
      extra: { top3_share: 0.7, other_lost: 250 },
    });
    const { onOpen } = setup("fixfirst");
    fireEvent.click(
      screen.getByRole("button", { name: "Simulate fix: Refund status" }),
    );
    expect(onOpen).toHaveBeenLastCalledWith(
      expect.objectContaining({ topic_id: "refund" }),
      "simulate",
    );
    const cancel = screen.getByRole("button", {
      name: "Open topic: Cancel subscription",
    });
    expect(cancel).toHaveTextContent("Open new topic");
    fireEvent.click(cancel);
    expect(onOpen).toHaveBeenLastCalledWith(
      expect.objectContaining({ topic_id: "cancel" }),
      undefined,
    );
    // Each action shows on its row's hover or focus.
    expect(
      screen.getByRole("button", {
        name: "Copy feature request: Change delivery address",
      }),
    ).toBeInTheDocument();
    // Below average and High volume say what kind of fix it is.
    const track = screen.getByRole("button", {
      name: /^Track an order: 100 unresolved/,
    });
    expect(within(track).getByText("Below average")).toBeVisible();
    // Those in none of these topics add up in one Other row.
    expect(
      screen.getByRole("button", {
        name: "Other: 250 unresolved in none of the topics",
      }),
    ).toBeVisible();
  });

  it("offers the fix plan in Simulate fix's place where nothing can replay the cases", () => {
    reads.simulateReady = false;
    reads.views.fixfirst = envelope("fixfirst", {
      items: [
        row({
          topic_id: "refund",
          name: "Refund status",
          chips: ["got_worse"],
          action: { id: "simulate_fix", label: "Simulate fix" },
        }),
      ],
    });
    const { onOpen } = setup("fixfirst");
    expect(
      screen.queryByRole("button", { name: "Simulate fix: Refund status" }),
    ).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Fix plan: Refund status" }),
    );
    expect(onOpen).toHaveBeenLastCalledWith(
      expect.objectContaining({ topic_id: "refund" }),
      "fix",
    );
  });

  it("names a week as this week in a Fix first feature request", async () => {
    reads.views.fixfirst = envelope("fixfirst", {
      items: [
        row({
          topic_id: "address",
          name: "Change delivery address",
          chips: ["no_tool"],
          action: { id: "copy_request", label: "Copy feature request" },
        }),
      ],
    });
    setup("fixfirst");
    fireEvent.click(
      screen.getByRole("button", {
        name: "Copy feature request: Change delivery address",
      }),
    );
    await waitFor(() =>
      expect(copyToClipboard).toHaveBeenCalledWith(
        expect.stringContaining("“Change delivery address” this week"),
      ),
    );
  });

  it("draws the Other row when every lost unit is in no topic", () => {
    reads.views.fixfirst = envelope("fixfirst", {
      answer: { text: "Other · 18 runs unresolved" },
      items: [],
      extra: { total_lost: 18, other_lost: 18 },
    });
    setup("fixfirst");
    expect(screen.getByText("Other · 18 runs unresolved")).toBeVisible();
    expect(
      screen.getByRole("button", {
        name: "Other: 18 unresolved in none of the topics",
      }),
    ).toBeVisible();
    expect(
      screen.queryByText("No qualifying groups in this period."),
    ).toBeNull();
  });

  it("puts the rule under the rows the answer adds up", () => {
    reads.views.fixfirst = envelope("fixfirst", {
      items: ["a", "b", "c", "d"].map((id) =>
        row({ topic_id: id, name: `Topic ${id}`, chips: ["always_low"] }),
      ),
      extra: { total_lost: 400, rule_k: 2, rule_share: 0.5, other_lost: 0 },
    });
    setup("fixfirst");
    expect(
      screen.getByText("Top 2 · 50% of everything unresolved"),
    ).toBeVisible();
  });
});

// Each Where the money goes row's chips, and call time on a voice project.
describe("Where the money goes, row by row", () => {
  it("says which topics cost past their traffic, could run cheaper or escalate most", () => {
    reads.views.spend = envelope("spend", {
      items: [
        {
          topic_id: "address",
          name: "Change delivery address",
          session_share: 0.02,
          spend_share: 0.06,
          spend_usd: 400,
          unserved_spend_usd: 300,
          overspend: true,
          ratio: 3.1,
          could_run_cheaper: false,
        },
        {
          topic_id: "track",
          name: "Track an order",
          session_share: 0.26,
          spend_share: 0.25,
          spend_usd: 1900,
          unserved_spend_usd: 100,
          overspend: false,
          ratio: 0.96,
          could_run_cheaper: true,
        },
      ],
      extra: {
        spend_usd: 7840,
        voice: false,
        other: { sessions: 649, session_share: 0.72, spend_share: 0.69 },
      },
    });
    const { onOpen } = setup("spend");
    // What the rows leave out, so their shares add up.
    expect(screen.getByTestId("spend-other")).toHaveTextContent(
      /^Other: 69% of spend for 72% of sessions$/,
    );
    const address = screen.getByRole("button", {
      name: /^Change delivery address/,
    });
    // One decimal under 10x, so 2.5x never reads as 3x.
    expect(within(address).getByText("Costs 3.1x its traffic")).toBeVisible();
    // A cheaper model that would do is named on its row, and the row opens
    // the topic's plan at its Cheaper model step.
    const track = screen.getByRole("button", { name: /^Track an order/ });
    expect(within(track).getByText("Could run cheaper")).toBeVisible();
    fireEvent.click(track);
    expect(onOpen).toHaveBeenLastCalledWith(
      expect.objectContaining({ topic_id: "track" }),
      "route",
    );
    fireEvent.click(address);
    expect(onOpen).toHaveBeenLastCalledWith(
      expect.objectContaining({ topic_id: "address" }),
      undefined,
    );
  });

  it("names the most escalated topic on a voice project", () => {
    reads.views.spend = envelope("spend", {
      items: [
        {
          topic_id: "billing",
          name: "Billing",
          session_share: 0.3,
          spend_share: 0.3,
          call_hours: 12,
          unserved_call_hours: 2,
          overspend: false,
          ratio: 1,
        },
      ],
      extra: {
        voice: true,
        call_hours: 40,
        most_escalated: { topic_id: "billing", name: "Billing", rate: 0.42 },
      },
    });
    setup("spend");
    // In the totals, and as the chip on its own row.
    expect(screen.getAllByText("Most escalated")).toHaveLength(2);
    expect(screen.getByText("42% handed to a person")).toBeVisible();
  });
});

// The Eval menu is the card's own, with the project's default marked.
describe("Evals vs users, its eval", () => {
  it("marks the default eval in the card's own menu", () => {
    reads.views.evals = envelope("evals", {
      items: [],
      extra: {
        eval_id: "e1",
        evals: [
          { id: "e1", label: "Task completion", default: true },
          { id: "e2", label: "Tone" },
        ],
      },
    });
    setup("evals");
    fireEvent.click(
      screen.getByRole("button", { name: "Eval: Task completion" }),
    );
    expect(
      screen.getByRole("menuitem", { name: /^Task completion/ }),
    ).toHaveTextContent("Default");
    expect(
      screen.getByText("For this card only; the toolbar keeps its measure."),
    ).toBeVisible();
  });
});
