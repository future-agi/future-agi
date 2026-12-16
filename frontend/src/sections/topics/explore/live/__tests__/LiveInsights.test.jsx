import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, useLocation } from "react-router-dom";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { readHandoff } from "src/sections/projects/observeHandoff";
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

const setup = (view, { config, filters = scope.filters } = {}) => {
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

beforeEach(() => {
  reads.views = {};
  reads.grid = null;
  reads.calls = [];
  reads.error = false;
  reads.refetch.mockReset();
  globalThis.sessionStorage?.clear();
});

describe("Explore view states", () => {
  it("says a view that failed to load could not be loaded and offers Retry", () => {
    reads.error = true;
    setup("spend");
    expect(screen.getByText("Could not load this view.")).toBeVisible();
    expect(screen.queryByText("Could not draw this view.")).toBeNull();
    expect(screen.queryByText(EMPTY)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(reads.refetch).toHaveBeenCalledTimes(1);
  });

  it("says a failed view could not be drawn and offers Retry", () => {
    reads.views.spend = envelope("spend", { state: "cannot_draw" });
    setup("spend");
    expect(screen.getByText("Could not draw this view.")).toBeVisible();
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
    expect(screen.queryByText("Could not draw this view.")).toBeNull();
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

  it("keeps folded topics inside Others until it is opened", () => {
    reads.views.moved = moved;
    const { onOpen } = setup("moved");
    expect(
      screen.queryByRole("button", { name: /^Track an order/ }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Others \(2\)/ }));
    fireEvent.click(
      screen.getByRole("button", { name: "Track an order: +0.1" }),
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
      extra: { row_lens: "want", days },
    });
    setup("trends");
    expect(
      screen.getByRole("button", {
        name: "Return an item: 20,265 this week, ↑ 7%, Growing",
      }),
    ).toBeVisible();
    expect(
      screen.getByRole("button", {
        name: "Other: 6,216 this week, ↓ 3%, Steady",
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
        hidden_lost: 0,
      },
    });
    const { onOpen } = setup("fixfirst");
    expect(screen.getByText("Cumulative")).toBeInTheDocument();
    expect(screen.getByText("Lost")).toBeInTheDocument();
    expect(screen.getByText("Top 3 · 49% of everything lost")).toBeVisible();
    expect(
      screen.getByText("Not ranked: Talk to a human (handoff expected)"),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", { name: /^Talk to a human/ }),
    ).toBeNull();
    const address = screen.getByRole("button", {
      name: /^Change delivery address: 3,172 lost/,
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

  it("says what lost counts and who is not ranked in the server's words", () => {
    const lostNote =
      "Lost: ended unresolved, plus escalated where the agent has no tool";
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
        hidden_lost: 0,
      },
    });
    setup("fixfirst");
    expect(screen.getByText(lostNote)).toBeVisible();
    // The Lost column says it too.
    expect(screen.getByTitle(lostNote)).toHaveTextContent("Lost");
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

describe("Struggles with no error", () => {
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
    expect(within(promo).getByText("No errors")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Signal: Re-asked" }));
    expect(screen.queryByRole("menuitem", { name: "Left early" })).toBeNull();
    fireEvent.click(screen.getByRole("menuitem", { name: "Left mid-way" }));
    expect(lastParams("silent").signal).toBe("left_mid");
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
    const promo = screen.getByRole("button", { name: /^Promo code/ });
    const divider = screen.getByText("Other topics");
    const cancel = screen.getByRole("button", { name: /^Cancel/ });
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
    expect(screen.getByRole("button", { name: /^Cancel/ })).toBeVisible();
    expect(screen.queryByText("Other topics")).toBeNull();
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
    expect(screen.queryByText("Could not draw this view.")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Ask these sessions" }),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Create eval" }));
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/evaluations",
    );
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

  it("keeps the eval and outcome rates on the rows", () => {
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
      extra: { evals: [{ id: "e1", label: "Task completion" }] },
    });
    setup("evals");
    expect(screen.getByText("89% eval")).toBeVisible();
    expect(screen.getByText("61% resolved")).toBeVisible();
  });
});
