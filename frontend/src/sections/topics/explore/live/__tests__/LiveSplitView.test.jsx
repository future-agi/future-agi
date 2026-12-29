import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import LiveSplitView from "../LiveSplitView";

// Split view on live Topics: a picture per topic with a clear gap, a dot row
// per topic, the quiet ones folded, and the ways on when nothing splits.

vi.mock("src/components/iconify", () => ({ default: () => null }));

const MEASURE = {
  id: "resolution_rate",
  label: "Resolution rate",
  unit: "pct",
  higher_is_better: true,
};
const LENS = { id: "want", name: "What users want" };
const TOPICS = [
  { id: "refunds", name: "Refunds" },
  { id: "orders", name: "Track an order" },
  { id: "login", name: "Login" },
];
const BREAKDOWN = {
  property: { key: "prompt_version", label: "Prompt Version", kind: "enum" },
  note: null,
  sessions_total: 1200,
  values: [
    { v: "v2.4", label: "v2.4", sessions: 600 },
    { v: "v2.3", label: "v2.3", sessions: 500 },
    { v: "__other__", label: "Other", sessions: 100, is_other: true },
  ],
  rows: [
    {
      topic_id: "refunds",
      sessions: 500,
      value: 0.7,
      gap_label: "↓30",
      quiet: false,
      cells: [
        { v: "v2.4", sessions: 250, value: 0.55, worse: true },
        { v: "v2.3", sessions: 250, value: 0.85 },
      ],
    },
    {
      topic_id: "orders",
      sessions: 400,
      value: 0.9,
      gap_label: "3-point spread",
      quiet: true,
      cells: [
        { v: "v2.4", sessions: 200, value: 0.89 },
        { v: "v2.3", sessions: 150, value: 0.92 },
        { v: "__other__", sessions: 50, value: 0.9 },
      ],
    },
    {
      topic_id: "login",
      sessions: 300,
      value: 0.8,
      gap_label: "one value only",
      quiet: true,
      cells: [{ v: "v2.4", sessions: 300, value: 0.8 }],
    },
  ],
};

const view = (props = {}) => {
  const handlers = {
    onBack: vi.fn(),
    onSplit: vi.fn(),
    onRemoveFilter: vi.fn(),
  };
  render(
    <LiveSplitView
      breakdown={BREAKDOWN}
      topics={TOPICS}
      measure={MEASURE}
      lens={LENS}
      topicPath={(topic) => `/topic/${topic.id}`}
      {...handlers}
      {...props}
    />,
  );
  return handlers;
};

describe("Split view", () => {
  it("titles the view by the lens, the measure and the split", () => {
    view();
    expect(
      screen.getByRole("heading", {
        name: "What users want · Resolution rate by Prompt Version",
      }),
    ).toBeVisible();
  });

  it("pictures a clear gap with the worse value and by how much", () => {
    view();
    const tile = screen.getByRole("link", {
      name: "Refunds: Prompt Version v2.4 is 30 points worse than the rest of the topic",
    });
    expect(tile).toHaveAttribute("href", "/topic/refunds");
    expect(within(tile).getByText("v2.4 ↓30 points")).toBeVisible();
    expect(within(tile).getByText("55% vs 85%")).toBeVisible();
  });

  it("colours only the value the server calls worse", () => {
    view();
    const row = screen.getByRole("link", {
      name: "Refunds, v2.4 30 points worse",
    });
    expect(row.querySelectorAll('[data-tone="worse"]')).toHaveLength(1);
    expect(row.querySelector('[data-tone="better"]')).toBeNull();
    expect(within(row).getByText("↓30")).toBeVisible();
  });

  it("says how many of a value's sessions have a value of the measure", () => {
    const cells = [
      { v: "v2.4", sessions: 250, measured: 35, value: 0.55, worse: true },
      { v: "v2.3", sessions: 250, measured: 250, value: 0.85 },
    ];
    view({
      breakdown: {
        ...BREAKDOWN,
        rows: [{ ...BREAKDOWN.rows[0], cells }, ...BREAKDOWN.rows.slice(1)],
      },
    });
    const row = screen.getByRole("link", {
      name: "Refunds, v2.4 30 points worse",
    });
    const titles = [...row.querySelectorAll("[title]")].map((dot) =>
      dot.getAttribute("title"),
    );
    expect(titles.join("\n")).toContain("250 sessions, 35 with a value");
    expect(
      titles.filter((title) => title.includes("with a value")),
    ).toHaveLength(1);
  });

  it("folds the topics with no big difference until asked", () => {
    view();
    const fold = screen.getByRole("button", {
      name: /2 topics: no big difference/,
    });
    expect(fold).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("link", { name: /^Track an order/ })).toBeNull();
    fireEvent.click(fold);
    expect(fold).toHaveAttribute("aria-expanded", "true");
    expect(
      screen.getByRole("link", { name: "Track an order, 3-point spread" }),
    ).toBeVisible();
    expect(
      screen.getByRole("link", { name: "Login, one value only" }),
    ).toBeVisible();
  });

  // A week with one model said "No clear gap" and "no big difference", as
  // though something had been compared.
  it("says when the split has only one value", () => {
    const rows = BREAKDOWN.rows.map((row) => ({
      ...row,
      quiet: true,
      cells: [{ v: "v2.4", sessions: row.sessions, value: row.value }],
    }));
    const values = [
      { v: "v2.4", label: "v2.4", sessions: 1100 },
      { v: "__unset__", label: "Not set", sessions: 100, is_unset: true },
    ];
    view({ breakdown: { ...BREAKDOWN, values, rows } });
    expect(
      screen.getByText(
        "Only one Prompt Version in this period (v2.4), so there is nothing to compare",
      ),
    ).toBeVisible();
    expect(screen.queryByText("No clear gap")).toBeNull();
    expect(screen.queryByText(/no big difference/)).toBeNull();
    expect(screen.getByRole("button", { name: /3 topics/ })).toBeVisible();
  });

  // Two thirds of the first real run were in no topic: a split that left them
  // out ranked its values by the rest.
  describe("the sessions in none of the topics", () => {
    const withRest = {
      ...BREAKDOWN,
      other: {
        topic_id: "__other__",
        sessions: 649,
        value: 0.72,
        gap_label: "",
        quiet: true,
        cells: [
          { v: "v2.4", sessions: 350, value: 0.6 },
          { v: "v2.3", sessions: 299, value: 0.86 },
        ],
      },
    };
    const rest = () => document.querySelector('[data-split-row="other"]');

    it("are the last row, with nothing to open or called out", () => {
      view({ breakdown: withRest });
      expect(rest()).toHaveTextContent(/^Other72%/);
      expect(rest()).not.toHaveAttribute("href");
      expect(rest().querySelector("[data-tone]")).toBeNull();
      expect(
        rest().querySelector('[title*="v2.4 · 60%"][title*="350 sessions"]'),
      ).not.toBeNull();
      expect(within(rest()).getByText("Other")).toHaveAttribute(
        "title",
        "649 sessions in none of the topics",
      );
    });

    it("say they may have had no problem where the AI falls short", () => {
      view({
        breakdown: withRest,
        lens: { id: "short", name: "Where AI falls short" },
      });
      expect(rest()).toHaveTextContent(/^No problem, or in no topic/);
    });

    it("say they may have shown no feeling on How users feel", () => {
      view({
        breakdown: withRest,
        lens: { id: "feel", name: "How users feel" },
      });
      expect(rest()).toHaveTextContent(/^Showed no feeling, or in no topic/);
    });

    it("are left out while a search is for topics, and when there are none", () => {
      view({ breakdown: withRest, withOther: false });
      expect(rest()).toBeNull();
    });
  });

  it("keys each value's mark and rings the fold of small values", () => {
    view();
    const key = screen.getByLabelText("Values of Prompt Version");
    expect(within(key).getByText("v2.4")).toBeVisible();
    expect(within(key).getByText("v2.3")).toBeVisible();
    expect(within(key).getByText("All other values")).toBeVisible();
  });

  it("says how many filtered sessions it compares", () => {
    view({ filterCount: 2 });
    expect(screen.getByTestId("split-scope")).toHaveTextContent(
      "1,200 sessions · 2 filters",
    );
  });

  it("goes back to the bars", () => {
    const { onBack } = view();
    fireEvent.click(screen.getByRole("button", { name: "Back to bars" }));
    expect(onBack).toHaveBeenCalled();
  });
});

describe("a split with nothing to split", () => {
  const blocked = (reason, message) => ({
    ...BREAKDOWN,
    property: { key: "model", label: "Model" },
    rows: [],
    values: [],
    blocked: {
      reason,
      message,
      suggestions: [
        { key: "metadata.plan_tier", label: "Plan tier" },
        { key: "prompt_version", label: "Prompt version" },
      ],
    },
  });

  it("offers other splits, removing the filter, or the bars", () => {
    const { onSplit, onRemoveFilter, onBack } = view({
      breakdown: blocked(
        "single_value_filter",
        "Your filter keeps one Model value (gpt-5.1-mini), so there is nothing to split.",
      ),
    });
    expect(screen.getByRole("status")).toHaveTextContent(
      /nothing to split\. Remove the filter to compare every Model value/,
    );
    expect(screen.getByText("One value of Model")).toBeVisible();
    // Each is titled as the Split by trigger titles the same key.
    expect(
      screen.getByRole("button", { name: "Prompt version" }),
    ).toHaveAttribute("title", "prompt_version (Prompt version) · System");
    expect(screen.getByRole("button", { name: "Plan tier" })).toHaveAttribute(
      "title",
      "metadata.plan_tier (Plan tier) · Attribute",
    );
    fireEvent.click(screen.getByRole("button", { name: "Plan tier" }));
    expect(onSplit).toHaveBeenCalledWith({
      key: "metadata.plan_tier",
      label: "Plan tier",
    });
    fireEvent.click(screen.getByRole("button", { name: "Remove filter" }));
    expect(onRemoveFilter).toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Back to bars" }));
    expect(onBack).toHaveBeenCalled();
  });

  it("says no values are recorded and how to go on", () => {
    view({
      breakdown: blocked(
        "no_values",
        "No values of Model are recorded on these sessions.",
      ),
    });
    expect(screen.getByRole("status")).toHaveTextContent(
      "No values of Model are recorded on these sessions. Pick another attribute in Split by, or choose None.",
    );
    expect(screen.getByText("No values recorded")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Remove filter" })).toBeNull();
    expect(screen.getByRole("button", { name: "Back to bars" })).toBeVisible();
  });
});
