import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ThemeProvider, alpha, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { seriesColor } from "src/theme/data-colors";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/copyToClipboard", () => ({
  copyToClipboard: vi.fn(async () => true),
}));

import { enqueueSnackbar } from "notistack";
import { copyToClipboard } from "src/utils/copyToClipboard";
import TopicAttention from "../TopicAttention";
import { shortDay } from "../exploreModel";

const theme = createTheme({ palette: palette("light"), typography });
const measure = {
  id: "resolution_rate",
  label: "Resolution rate",
  unit: "pct",
  higher_is_better: true,
};
const DAY = 86400000;
// Consecutive days from Nov 18, one value each.
const days = (values, from = "2026-11-18") =>
  values.map((value, i) => ({
    date: new Date(Date.parse(from) + i * DAY).toISOString().slice(0, 10),
    value,
  }));

// The server's hero: a drop after a release, with a goal to get back to.
const refund = {
  id: "refund",
  name: "Refund status",
  lens: "want",
  live: true,
  hero: true,
  basic: false,
  sessions: 12500,
  measure: { value: 0.61, previous: 0.92, delta: 0.61 - 0.92 },
  outcomes: { resolved: 7625, partial: 500, escalated: 1000, unresolved: 3375 },
  chips: ["got_worse"],
  kind: "regression",
  chip: "got_worse",
  action: { id: "simulate_fix", label: "Simulate fix" },
  tooltip: "Resolution rate 92% to 61% this week.",
  filteredNote: null,
  headline: "Refund status dropped after v2.4",
  goal: 0.9,
  comparison: "Previous 7 days",
  sparkline: days([1700, 1800, 1750, 1800, 1790, 1820, 1840]),
  daily: days([
    0.92, 0.91, 0.92, 0.92, 0.92, 0.92, 0.92, 0.62, 0.6, 0.61, 0.6, 0.61, 0.6,
    0.61,
  ]).map((p) => ({ ...p, sessions: 900 })),
  marker: { date: "2026-11-25", label: "Prompt v2.4", release: true },
};
// A topic first seen this week.
const cancel = {
  id: "cancel",
  name: "Cancel subscription",
  lens: "want",
  live: true,
  basic: false,
  sessions: 7200,
  measure: { value: 0.29, previous: null, delta: null },
  outcomes: { resolved: 2088, partial: 0, escalated: 0, unresolved: 5112 },
  chips: ["new"],
  kind: "new",
  chip: "new",
  action: { id: "open_topic", label: "Open topic" },
  tooltip: "First seen Nov 25. 71% end unresolved.",
  filteredNote: null,
  headline: "Cancel subscription",
  goal: null,
  comparison: "Previous 7 days",
  sparkline: days([0, 1100, 1180, 1200, 1210, 1230, 1240], "2026-11-25"),
  daily: [],
  marker: null,
};
// Users ask for something the agent has no tool for.
const address = {
  id: "address",
  name: "Change delivery address",
  lens: "want",
  live: true,
  basic: false,
  sessions: 900,
  measure: { value: 0.04, previous: 0.05, delta: 0.04 - 0.05 },
  outcomes: { resolved: 36, partial: 30, escalated: 90, unresolved: 744 },
  chips: ["no_tool"],
  kind: "unmet",
  chip: "no_tool",
  action: { id: "copy_request", label: "Open topic" },
  tooltip:
    "Users ask for it, but the agent has no tool that can do it. 93% end badly.",
  filteredNote: null,
  headline: "Change delivery address",
  goal: null,
  comparison: "Previous 7 days",
  sparkline: days([130, 128, 131, 127, 129, 125, 130], "2026-11-25"),
  daily: [],
  marker: null,
};

const handlers = () => ({
  onOpen: vi.fn(),
  onWhy: vi.fn(),
  onFix: vi.fn(),
  onMore: vi.fn(),
});
const renderCards = (props = {}) => {
  const calls = handlers();
  const { container } = render(
    <ThemeProvider theme={theme}>
      <TopicAttention
        topics={[refund, cancel, address]}
        ranked={[refund, cancel, address]}
        measure={measure}
        {...calls}
        {...props}
      />
    </ThemeProvider>,
  );
  return { ...calls, container };
};

beforeEach(() => {
  vi.mocked(copyToClipboard).mockClear();
  vi.mocked(enqueueSnackbar).mockClear();
});

describe("Worth your attention on live Topics", () => {
  it("waits for the server's cards instead of showing a guessed lead", () => {
    renderCards({ ranked: null });
    const region = screen.getByRole("region", { name: "Worth your attention" });
    expect(
      within(region).getByRole("progressbar", { name: "Loading what changed" }),
    ).toBeInTheDocument();
    expect(within(region).queryByRole("heading", { level: 3 })).toBeNull();
    expect(screen.queryByText("Refund status")).toBeNull();
    expect(screen.getByRole("button", { name: "More views" })).toBeVisible();
  });

  it("leads with the drop, its goal and one action that tests a fix", () => {
    const { onWhy } = renderCards();
    expect(
      screen.getByRole("heading", {
        level: 3,
        name: "Refund status dropped after v2.4",
      }),
    ).toBeVisible();
    // "61% ↓ 31 goal 90%": no "92% →" and no "pp" in the stat row.
    expect(screen.getByText("61%")).toBeInTheDocument();
    expect(screen.getByText("↓ 31")).toBeInTheDocument();
    expect(screen.queryByText(/ pp$/)).toBeNull();
    expect(screen.queryByText("92% →")).toBeNull();
    expect(screen.getByText("goal 90%")).toBeInTheDocument();
    // The dashed line is labelled, and the release sits on its marker.
    expect(screen.getByText("Goal")).toBeInTheDocument();
    expect(screen.queryByText(/Suggested goal ·/)).toBeNull();
    expect(screen.getByText("Prompt v2.4")).toBeInTheDocument();
    // The line turns red at the release's own day (Nov 25), where its
    // marker stands, not on the day before it.
    expect(screen.getByTestId("hero-line-now")).toHaveAttribute(
      "data-from",
      "2026-11-25",
    );
    // The title already says it dropped.
    expect(screen.queryByText("Got worse")).toBeNull();
    expect(screen.getByRole("button", { name: "Simulate fix" })).toBeEnabled();
    // No explanation is saved for this window, so the card starts one.
    expect(screen.queryByRole("button", { name: /^Why it/ })).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Explain this change" }),
    );
    expect(onWhy).toHaveBeenCalledWith(refund);
  });

  it("names the drop only when it opens an explanation saved for this window", () => {
    const explained = { ...refund, why: { explanation_id: "e1" } };
    const { onWhy } = renderCards({ ranked: [explained, cancel, address] });
    fireEvent.click(screen.getByRole("button", { name: "Why it dropped" }));
    expect(onWhy).toHaveBeenCalledWith(explained);
  });

  it("names a rise as the decline on a measure where lower is better", () => {
    const worse = {
      ...refund,
      why: { explanation_id: "e1" },
      measure: { value: 0.31, previous: 0.08, delta: 0.23 },
    };
    renderCards({
      ranked: [worse, cancel, address],
      measure: {
        id: "ended_badly",
        label: "Ended badly",
        unit: "pct",
        higher_is_better: false,
      },
    });
    expect(
      screen.getByRole("button", { name: "Why it rose" }),
    ).toBeInTheDocument();
  });

  it("opens the saved explanation unfiltered when filters are on", async () => {
    // As the design's hero: "Why (unfiltered)", which says it opens the
    // explanation worked out on every session.
    const filtered = {
      ...refund,
      why: {
        explanation_id: "e1",
        cause: "Prompt v2.4",
        confidence: "likely",
      },
      filtered: true,
    };
    renderCards({ ranked: [filtered, cancel, address] });
    expect(screen.queryByRole("button", { name: /^Why it/ })).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Explain this change" }),
    ).toBeNull();
    const why = screen.getByRole("button", { name: "Why (unfiltered)" });
    fireEvent.mouseOver(why.closest("span"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Without the filter: Likely cause: Prompt v2\.4 · Likely\. Opens the explanation for all /,
    );
  });

  it("reads the page's filters, which a date-only filter turns on", () => {
    // The server's note leaves a date filter out, so the row says unfiltered.
    const saved = { ...refund, why: { explanation_id: "e1" } };
    const { onWhy } = renderCards({
      ranked: [saved, cancel, address],
      filtered: true,
    });
    expect(screen.queryByRole("button", { name: /^Why it/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Why (unfiltered)" }));
    expect(onWhy).toHaveBeenCalledWith(saved);
  });

  it("starts an explanation for the filtered sessions when none is saved", () => {
    const { onWhy } = renderCards({
      ranked: [refund, cancel, address],
      filtered: true,
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Explain this change" }),
    );
    expect(onWhy).toHaveBeenCalledWith(refund);
  });

  it("names the page's own unfiltered view over a row's note", () => {
    const noted = { ...refund, why: { explanation_id: "e1" }, filtered: true };
    renderCards({ ranked: [noted, cancel, address], filtered: false });
    expect(
      screen.getByRole("button", { name: "Why it dropped" }),
    ).toBeInTheDocument();
  });

  it("names an improvement as one when it opens its saved explanation", () => {
    const better = {
      ...refund,
      why: { explanation_id: "e1" },
      measure: { value: 0.92, previous: 0.61, delta: 0.31 },
    };
    const { onWhy } = renderCards({ ranked: [better, cancel, address] });
    expect(
      screen.queryByRole("button", { name: "Explain this change" }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "Why it rose" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Why it improved" }));
    expect(onWhy).toHaveBeenCalledWith(better);
  });

  it("names a fall as an improvement on a measure where lower is better", () => {
    const fewer = {
      ...refund,
      why: { explanation_id: "e1" },
      measure: { value: 0.08, previous: 0.31, delta: -0.23 },
    };
    const { onWhy } = renderCards({
      ranked: [fewer, cancel, address],
      measure: {
        id: "ended_badly",
        label: "Ended badly",
        unit: "pct",
        higher_is_better: false,
      },
    });
    expect(screen.queryByRole("button", { name: "Why it dropped" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Why it improved" }));
    expect(onWhy).toHaveBeenCalledWith(fewer);
  });

  it("names a fall as it went when the measure has no direction", () => {
    const fell = { ...refund, why: { explanation_id: "e1" } };
    renderCards({
      ranked: [fell, cancel, address],
      measure: {
        id: "attr:wait_s",
        label: "wait_s",
        unit: "pct",
        higher_is_better: null,
      },
    });
    expect(
      screen.getByRole("button", { name: "Why it dropped" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Why it improved" }),
    ).toBeNull();
  });

  it("starts an explanation for a rise with none saved", () => {
    const better = {
      ...refund,
      measure: { value: 0.92, previous: 0.61, delta: 0.31 },
    };
    const { onWhy } = renderCards({ ranked: [better, cancel, address] });
    expect(screen.queryByRole("button", { name: /^Why it/ })).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Explain this change" }),
    );
    expect(onWhy).toHaveBeenCalledWith(better);
  });

  it("shows a new topic's last day as a count over its daily bars", () => {
    renderCards();
    const card = screen.getByRole("button", {
      name: "Open topic: Cancel subscription",
    });
    expect(within(card).getByText("1,240")).toBeInTheDocument();
    expect(within(card).getByText("sessions on Dec 1")).toBeInTheDocument();
    expect(within(card).getByText("New")).toBeInTheDocument();
    // The bars start on the first day it was seen, in the design's soft
    // chart bars: a tint of the series colour, not a solid blue.
    const bars = within(card).getByLabelText(
      "Sessions a day: 1,100, 1,180, 1,200, 1,210, 1,230, 1,240",
    );
    expect(bars.firstChild).toHaveStyle({
      backgroundColor: alpha(seriesColor(theme, 0), 0.35),
    });
    expect(
      screen.queryByRole("button", { name: "Cancel subscription actions" }),
    ).toBeNull();
  });

  it("draws the release a side card's topic shipped on, before that day's bar", () => {
    const shipped = {
      ...cancel,
      marker: { date: "2026-11-27", label: "Prompt v2.4", release: true },
    };
    renderCards({
      topics: [refund, shipped, address],
      ranked: [refund, shipped, address],
    });
    const card = screen.getByRole("button", {
      name: "Open topic: Cancel subscription",
    });
    const line = within(card).getByTestId("card-release");
    const day = shortDay("2026-11-27");
    expect(line).toHaveAttribute("title", `Prompt v2.4 · ${day}`);
    expect(line.nextSibling).toHaveAttribute("title", `${day} · 1180`);
  });

  it("draws no line for a version only first seen in a sample", () => {
    const seen = {
      ...cancel,
      marker: { date: "2026-11-27", label: "v2.4", release: false },
    };
    renderCards({
      topics: [refund, seen, address],
      ranked: [refund, seen, address],
    });
    expect(screen.queryByTestId("card-release")).toBeNull();
  });

  it("shows a missing tool as its resolution with a calm outcome bar", () => {
    const { onOpen } = renderCards();
    const card = screen.getByRole("button", {
      name: "Open topic: Change delivery address",
    });
    expect(within(card).getByText("4%")).toBeInTheDocument();
    expect(within(card).getByText("resolved")).toBeInTheDocument();
    expect(within(card).getByText("No tool")).toBeInTheDocument();
    expect(within(card).getByLabelText(/^Resolved 4%/)).toHaveAttribute(
      "data-tone",
      "calm",
    );
    fireEvent.click(card);
    expect(onOpen).toHaveBeenCalledWith(address);
  });

  it("copies a feature request from the missing tool's ⋯ menu", async () => {
    const { onOpen } = renderCards();
    fireEvent.click(
      screen.getByRole("button", { name: "Change delivery address actions" }),
    );
    fireEvent.click(
      await screen.findByRole("menuitem", { name: "Copy feature request" }),
    );
    await waitFor(() => expect(copyToClipboard).toHaveBeenCalledTimes(1));
    expect(vi.mocked(copyToClipboard).mock.calls[0][0]).toContain(
      "asked for “Change delivery address”",
    );
    expect(vi.mocked(copyToClipboard).mock.calls[0][0]).toContain(
      "The agent has no tool for it.",
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Copied a feature request for Change delivery address",
        { variant: "success" },
      ),
    );
    // The menu sits beside the card, so it never opens the topic.
    expect(onOpen).not.toHaveBeenCalled();
  });

  it.each(["new", "unmet", "cost", "mix_changed"])(
    "offers no simulation when the lead's change is %s",
    (kind) => {
      renderCards({
        ranked: [
          { ...refund, kind, action: { id: "open_topic", label: "Open" } },
        ],
      });
      expect(screen.queryByRole("button", { name: "Simulate fix" })).toBeNull();
      expect(
        screen.getByRole("button", { name: "Open topic" }),
      ).toBeInTheDocument();
    },
  );

  it("offers Simulate fix on a live lead only where the server says a fix can be tried", () => {
    renderCards({
      ranked: [{ ...refund, action: { id: "open_topic", label: "Open" } }],
    });
    expect(screen.queryByRole("button", { name: "Simulate fix" })).toBeNull();
  });

  it("reads a story that counts as units a day against its count goal", () => {
    const tool = {
      ...refund,
      id: "tool",
      name: "Said it was done but the tool failed",
      headline: "Said it was done but the tool failed: 2×",
      countValue: { now: 1268.4, before: 646, unit: "count", delta: 622 },
      countGoal: 640,
      goal: null,
      marker: null,
      trend: days([600, 650, 640, 1200, 1250, 1268]),
    };
    renderCards({ topics: [tool], ranked: [tool] });
    expect(
      screen.getByRole("heading", {
        level: 3,
        name: "Said it was done but the tool failed: 2×",
      }),
    ).toBeVisible();
    expect(screen.getByText("1,268")).toBeVisible();
    expect(screen.getByText("sessions a day")).toBeVisible();
    expect(screen.getByText("goal < 640")).toBeVisible();
    expect(screen.queryByText("resolution rate")).toBeNull();
  });

  it("says there is no before when the filters keep only the release", () => {
    const note = "Filtered to v2.4 only, so there is no before";
    renderCards({
      ranked: [
        {
          ...refund,
          headline: "Refund status",
          measure: { value: 0.58, previous: null, delta: null },
          filteredNote: note,
        },
      ],
    });
    expect(screen.getByText(note)).toBeVisible();
  });

  // The coding card kept a green "↑ 7" beside 32% under "no before".
  it("draws no change beside a card with no before", () => {
    const note = "Filtered to Agent 1.9 only, so there is no before";
    renderCards({
      ranked: [
        {
          ...refund,
          headline: "Upgrade a dependency",
          measure: { value: 0.32, previous: 0.25, delta: 0.07 },
          filteredNote: note,
          noBefore: true,
        },
      ],
    });
    expect(screen.getByText(note)).toBeVisible();
    expect(screen.queryByText(/^[↑↓]/)).toBeNull();
  });

  it("shows a peak's share of that ask against everyone's", () => {
    const peak = {
      ...address,
      id: "cant",
      name: "Can't do this (no tool)",
      kind: "peaks",
      chip: "concentrated",
      action: { id: "open_topic", label: "Open topic" },
      lens: "short",
      cardTitle: "Can't do this (no tool) peaks on change an address",
      cardValue: { now: 0.79, before: 0.04, unit: "pct", delta: null },
    };
    renderCards({ ranked: [refund, peak] });
    const card = screen.getByRole("button", {
      name: "Open topic: Can't do this (no tool)",
    });
    expect(within(card).getByText("79%")).toBeVisible();
    // What the 79% is of, and which sessions the two bars are.
    expect(
      within(card).getByText("have this fault, vs 4% across all"),
    ).toBeVisible();
    expect(within(card).getByText("Peaks on change an address")).toBeVisible();
    expect(within(card).getByText("Change an address")).toBeVisible();
    expect(within(card).getByText("All sessions")).toBeVisible();
  });

  // QA: a peak's big number had an empty tooltip, while every other card's
  // number says what it counts.
  it("says what a peak's number counts in its tooltip", async () => {
    const peak = {
      ...address,
      id: "ignored",
      name: "Ignored request for a human",
      kind: "peaks",
      chip: "concentrated",
      action: { id: "open_topic", label: "Open topic" },
      cardTitle: "Ignored request for a human peaks on talk to a human",
      cardValue: { now: 0.42, before: 0.05, unit: "pct", delta: null },
      tooltip: null,
    };
    renderCards({ ranked: [refund, peak] });
    const card = screen.getByRole("button", {
      name: "Open topic: Ignored request for a human",
    });
    fireEvent.mouseOver(within(card).getByTestId("card-number"));
    await waitFor(() =>
      expect(
        screen.queryAllByRole("tooltip").map((tip) => tip.textContent),
      ).toContain(
        "42% of talk to a human sessions end ignored request for a human, against 5% across all sessions",
      ),
    );
  });

  // QA: the number's tooltip read "10% of fix ci runs…" while the title's
  // tooltip kept "Fix CI": it now names the ask as the server's line does.
  it("keeps the ask's own name in a peak's number tooltip", async () => {
    const peak = {
      ...address,
      id: "frustrated",
      name: "Frustrated",
      lens: "feel",
      kind: "peaks",
      chip: "concentrated",
      action: { id: "open_topic", label: "Open topic" },
      cardTitle: "Frustrated peaks on fix ci",
      cardValue: { now: 0.1, before: 0.03, unit: "pct", delta: null },
      tooltip: "10% of Fix CI runs end frustrated, against 3% across all runs.",
    };
    renderCards({ ranked: [refund, peak] });
    const card = screen.getByRole("button", { name: "Open topic: Frustrated" });
    fireEvent.mouseOver(within(card).getByTestId("card-number"));
    await waitFor(() =>
      expect(
        screen.queryAllByRole("tooltip").map((tip) => tip.textContent),
      ).toContain(
        "10% of Fix CI runs end frustrated, against 3% across all runs",
      ),
    );
  });

  // QA: "Neutral down 3 points" sat beside 74% and 70% (73.9 to 70.4): the
  // title now counts the points between the two numbers it prints.
  it("counts a drop's points between the rounded numbers it shows", () => {
    const neutral = {
      ...refund,
      id: "neutral",
      name: "Neutral",
      lens: "feel",
      hero: false,
      chips: [],
      action: { id: "open_topic", label: "Open topic" },
      tooltip: "",
      measure: { value: 0.704, previous: 0.739, delta: -0.035 },
      cardValue: { now: 0.704, before: 0.739, unit: "pct", delta: -0.035 },
      goal: null,
      marker: null,
    };
    renderCards({ ranked: [neutral, cancel, address] });
    const card = screen.getByRole("button", { name: "Open topic: Neutral" });
    expect(within(card).getByText("Neutral down 4 points")).toBeVisible();
    expect(within(card).getByTestId("card-number")).toHaveTextContent("70%");
  });

  // A concentration card showed only the topic's own rate and its week's
  // change (a green rise on a card flagged Concentrated).
  it("shows a concentration's group against the rest of its topic", () => {
    const refill = {
      ...address,
      id: "refill",
      name: "Prescription refill",
      kind: "concentration",
      chip: "concentrated",
      action: { id: "open_topic", label: "Open topic" },
      tooltip:
        "Version = Concierge 3.1 is 33 points lower on Prescription refill",
      cardTitle: "Prescription refill: worst on Concierge 3.1",
      cardValue: { now: 0.47, before: 0.8, unit: "pct", delta: -0.33 },
    };
    renderCards({ ranked: [refund, refill] });
    const card = screen.getByRole("button", {
      name: "Open topic: Prescription refill",
    });
    // The name, and the group on a line of its own, which one line cut off.
    expect(within(card).getByText("Prescription refill")).toBeVisible();
    expect(within(card).getByText("Worst on Concierge 3.1")).toBeVisible();
    expect(within(card).getByTestId("card-number")).toHaveTextContent("47%");
    expect(within(card).getByText("vs 80% for the rest")).toBeVisible();
    expect(within(card).getByText("Concierge 3.1")).toBeVisible();
    expect(within(card).getByText("Rest")).toBeVisible();
  });

  // How users feel's generated drops (74% to 71%) showed only "71%
  // resolution rate" with an outcome bar: nothing said they dropped.
  it("shows a generated drop's fall: its title, the value now and what it was, and its line", async () => {
    const neutral = {
      ...refund,
      id: "neutral",
      name: "Neutral",
      lens: "feel",
      hero: false,
      chips: [],
      action: { id: "open_topic", label: "Open topic" },
      tooltip:
        "Resolution rate 74% to 71% this week. Biggest drop this week: picked by the drop in resolution rate times sessions.",
      measure: { value: 0.71, previous: 0.74, delta: -0.03 },
      cardValue: { now: 0.71, before: 0.74, unit: "pct", delta: -0.03 },
      daily: days([
        0.75, 0.74, 0.74, 0.73, 0.74, 0.74, 0.74, 0.72, 0.71, 0.71, 0.7, 0.71,
        0.71, 0.71,
      ]),
      goal: null,
      marker: null,
    };
    renderCards({ ranked: [neutral, cancel, address] });
    const card = screen.getByRole("button", { name: "Open topic: Neutral" });
    const title = within(card).getByText("Neutral down 3 points");
    expect(within(card).getByTestId("card-number")).toHaveTextContent("71%");
    expect(within(card).getByText("now")).toBeVisible();
    expect(within(card).getByTestId("card-drop-was")).toHaveTextContent("74%");
    expect(within(card).getByTestId("card-drop-line")).toHaveAttribute(
      "aria-label",
      "Resolution rate a day: from 74% to 71% now",
    );
    // The drop is the title: no "Got worse" chip and no outcome bar.
    expect(within(card).queryByText("Got worse")).toBeNull();
    const tips = () =>
      screen.queryAllByRole("tooltip").map((tip) => tip.textContent);
    fireEvent.mouseOver(within(card).getByTestId("card-number"));
    await waitFor(() =>
      expect(tips()).toContain("Resolution rate · Was 74% (previous 7 days)"),
    );
    fireEvent.mouseOver(title);
    await waitFor(() =>
      expect(
        tips().some((tip) =>
          tip.startsWith(
            "Neutral down 3 points: Resolution rate 74% to 71% this week.",
          ),
        ),
      ).toBe(true),
    );
  });

  it("shows no section when the server has no story", () => {
    renderCards({ ranked: [] });
    expect(
      screen.queryByRole("region", { name: "Worth your attention" }),
    ).toBeNull();
  });

  it("draws equal cards and no hero when the server picks none", () => {
    renderCards({ ranked: [{ ...refund, hero: false }, cancel, address] });
    expect(
      screen.getByRole("region", { name: "Worth your attention" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("heading", { level: 3 })).toBeNull();
    expect(screen.queryByRole("button", { name: "Simulate fix" })).toBeNull();
    for (const name of [
      "Refund status",
      "Cancel subscription",
      "Change delivery address",
    ])
      expect(
        screen.getByRole("button", { name: `Open topic: ${name}` }),
      ).toBeInTheDocument();
  });

  it("falls back to the topics themselves when there is no server ranking", () => {
    renderCards({ ranked: undefined });
    expect(
      screen.getByRole("region", { name: "Worth your attention" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.getAllByRole("heading", { level: 3 })).toHaveLength(1);
  });

  it("never promotes a topic with no sessions in scope", () => {
    renderCards({
      topics: [{ ...refund, sessions: 0 }, cancel, address],
      ranked: undefined,
    });
    expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent(
      "Change delivery address",
    );
    expect(
      screen.queryByRole("button", { name: "Open topic: Refund status" }),
    ).toBeNull();
  });

  it("says so when filters leave no sessions, rather than leading with 0", () => {
    const empty = [refund, cancel, address].map((t) => ({
      ...t,
      sessions: 0,
      filtered: true,
    }));
    renderCards({ topics: empty, ranked: [] });
    expect(screen.queryByRole("heading", { level: 3 })).toBeNull();
    expect(
      screen.getByText("No sessions match these filters"),
    ).toBeInTheDocument();
  });

  it("names the lead's measure, and shows only a change a row would show", () => {
    const small = {
      ...refund,
      measure: { value: 0.61, previous: 0.652, delta: 0.61 - 0.652 },
    };
    const { container } = renderCards({ ranked: [small, cancel, address] });
    expect(screen.getByText("resolution rate")).toBeInTheDocument();
    // 4.2 points is under the table's 5: no chip, as on its row.
    expect(screen.queryByText(/^[↑↓]/)).toBeNull();
    // Nor does the line turn red for it.
    const strokes = [...container.querySelectorAll("svg path")].map((path) =>
      path.getAttribute("stroke"),
    );
    expect(strokes.length).toBeGreaterThan(0);
    expect(strokes).not.toContain(theme.palette.error.main);
  });

  it("gives a money chip's own amount in its tooltip", async () => {
    const cost = {
      id: "cost_per_session",
      label: "Cost per session",
      unit: "usd",
      higher_is_better: false,
    };
    const pricier = {
      ...refund,
      kind: "cost",
      headline: "Refund status",
      goal: null,
      marker: null,
      measure: { value: 0.05, previous: 0.038, delta: 0.012 },
    };
    const { container } = renderCards({
      measure: cost,
      ranked: [pricier, cancel, address],
    });
    const chip = screen.getByText("↑ $0.012");
    // Grey, as is the line: nothing tests a cost.
    expect(chip).toHaveStyle({ color: theme.palette.text.secondary });
    const strokes = [...container.querySelectorAll("svg path")].map((path) =>
      path.getAttribute("stroke"),
    );
    expect(strokes).not.toContain(theme.palette.error.main);
    fireEvent.mouseOver(chip);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Up \$0\.012 from .*\. Not tested, so it may be chance$/,
    );
  });

  it("draws a card's rise of a cost in grey", () => {
    const pricier = {
      ...refund,
      id: "code",
      name: "Code writing",
      hero: false,
      chip: "worth_a_look",
      action: { id: "open_topic", label: "Open topic" },
      measure: { value: 0.15, previous: 0.1, delta: 0.05, q: null },
      cardValue: { now: 0.15, before: 0.1, unit: "usd", delta: 0.05 },
      daily: days([0.1, 0.1, 0.11, 0.1, 0.12, 0.15, 0.16]),
      goal: null,
      marker: null,
    };
    renderCards({
      measure: {
        id: "cost_per_session",
        label: "Cost per session",
        unit: "usd",
        higher_is_better: false,
      },
      ranked: [refund, pricier],
    });
    const card = screen.getByRole("button", {
      name: "Open topic: Code writing",
    });
    const line = within(card).getByTestId("card-drop-line");
    expect(line.querySelector("path")).toHaveAttribute(
      "stroke",
      theme.palette.text.secondary,
    );
  });

  // QA: the cost card's line showed only the topic name, without the
  // design's "Same answers for less: … on a cheaper route" headline.
  it("titles the cost card with its cheaper route", () => {
    const route = {
      ...refund,
      id: "status",
      name: "Order status",
      hero: false,
      kind: "cost",
      chip: "cheaper",
      goal: null,
      marker: null,
      cardTitle:
        "Same answers for less: Order status on a cheaper route (estimated 43% lower cost)",
      cardValue: { now: 0.07, before: 0.04, unit: "usd", delta: null },
    };
    renderCards({ ranked: [refund, route] });
    expect(
      screen.getByText(
        "Same answers for less: Order status on a cheaper route (estimated 43% lower cost)",
      ),
    ).toBeInTheDocument();
    // The design drops a kind chip that repeats the title (overview.js
    // chipRepeats): a cost card shows none, whichever the server sent.
    expect(screen.queryByText("Could run cheaper")).not.toBeInTheDocument();
    expect(screen.queryByText("Costs the most")).not.toBeInTheDocument();
  });

  it("shows no Costs the most chip on a cost card", () => {
    const route = {
      ...refund,
      id: "status",
      name: "Order status",
      hero: false,
      kind: "cost",
      chip: "costs_most",
      chips: ["costs_most"],
      goal: null,
      marker: null,
      cardTitle: "Same answers for less: Order status on a cheaper route",
      cardValue: { now: 0.07, before: null, unit: "usd", delta: null },
    };
    renderCards({ ranked: [refund, route] });
    expect(
      screen.getByText(
        "Same answers for less: Order status on a cheaper route",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("Costs the most")).not.toBeInTheDocument();
  });

  it("labels the days the chart spans, days with no reading included", () => {
    // Three days in the middle have no reading; the chart still spans 14.
    const gaps = {
      ...refund,
      daily: refund.daily.map((point, i) =>
        i >= 3 && i <= 5 ? { ...point, value: null } : point,
      ),
    };
    renderCards({ ranked: [gaps, cancel, address] });
    // Shown at rest, beside a goal: the chart's own days by name, for the
    // number beside the title is of the page's period.
    expect(screen.getByText("Daily, Nov 18 to Dec 1")).toBeInTheDocument();
  });

  it("names the period of the lead's number, whose chart spans other days", () => {
    renderCards({
      ranked: [{ ...refund, periodLabel: "Past 30D" }, cancel, address],
    });
    expect(screen.getByText("resolution rate, Past 30D")).toBeVisible();
  });

  // The overview ended at 33% from 3 sessions, the topic's page at 28%.
  it("ends the lead's line before a day of too few sessions, and says so", () => {
    const daily = refund.daily.map((point, i) =>
      i === 13 ? { ...point, value: 0.33, sessions: 3 } : point,
    );
    renderCards({ ranked: [{ ...refund, daily }, cancel, address] });
    expect(
      screen.getByText(
        "Daily, Nov 18 to 30 · days of fewer than 5 sessions are too few for a rate",
      ),
    ).toBeVisible();
    fireEvent.keyDown(screen.getByRole("slider"), { key: "End" });
    const tip = screen.getByTestId("trend-tip");
    expect(tip).toHaveTextContent("Nov 30");
    expect(tip).not.toHaveTextContent("33%");
  });

  it("says why a topic with fewer sessions is here, and how many it had", () => {
    const rewriting = {
      ...address,
      id: "rewriting",
      name: "Rewriting",
      kind: "fewer",
      chip: "fewer",
      sessions: 34,
      action: { id: "open_topic", label: "Open topic" },
      cardTitle: "Rewriting down 42% this week",
      cardValue: { now: 34, before: 59, unit: "count", delta: -25 },
    };
    renderCards({ ranked: [refund, rewriting] });
    const card = screen.getByRole("button", { name: "Open topic: Rewriting" });
    expect(within(card).getByText("Rewriting")).toBeVisible();
    expect(within(card).getByText("Down 42% this week")).toBeVisible();
    expect(within(card).getByTestId("card-number")).toHaveTextContent("34");
    expect(within(card).getByText("sessions, was 59")).toBeVisible();
  });

  it("says which way a change went and what it is measured against", async () => {
    renderCards();
    fireEvent.mouseOver(screen.getByText("↓ 31"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Down 31 points from 92% (previous 7 days)",
    );
  });

  it("opens the lead's story from its title words", async () => {
    renderCards();
    fireEvent.mouseOver(screen.getByText("Refund status dropped after v2.4"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Resolution rate 92% to 61% this week.",
    );
  });

  it("reads a day in a tip beside the crosshair, the caption row as it was", () => {
    renderCards();
    fireEvent.keyDown(screen.getByRole("slider"), { key: "End" });
    const tip = screen.getByTestId("trend-tip");
    expect(tip).toHaveTextContent(shortDay(refund.daily.at(-1).date));
    expect(tip).toHaveTextContent("61%");
    expect(tip).toHaveTextContent("+1 pt vs the day before");
    expect(tip).toHaveTextContent("900 sessions");
    fireEvent.keyDown(screen.getByRole("slider"), { key: "ArrowLeft" });
    expect(screen.getByTestId("trend-tip")).toHaveTextContent(
      "−1 pt vs the day before",
    );
  });

  it("says no change against the day before under half a point", () => {
    // The last day reads 60.3% against 60% the day before.
    const flat = {
      ...refund,
      daily: refund.daily.map((point, i, all) =>
        i === all.length - 1 ? { ...point, value: 0.603 } : point,
      ),
    };
    renderCards({ ranked: [flat, cancel, address] });
    fireEvent.keyDown(screen.getByRole("slider"), { key: "End" });
    const tip = screen.getByTestId("trend-tip");
    expect(tip).toHaveTextContent("60%");
    expect(tip).not.toHaveTextContent("vs the day before");
  });

  it("reads the release's own day from its label, naming the release", async () => {
    renderCards();
    fireEvent.pointerMove(screen.getByText("Prompt v2.4"));
    // On its day the readout names the release, as the topic chart does.
    expect(screen.getByRole("slider")).toHaveAttribute(
      "aria-valuetext",
      "Nov 25 · Prompt v2.4 · 62%",
    );
    fireEvent.mouseOver(screen.getByText("Prompt v2.4"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Prompt v2.4 · Nov 25",
    );
  });

  it("draws only the stretch below the goal in the alarm colour", () => {
    // No release: the line turns red after its last reading at the goal.
    const { container } = renderCards({
      ranked: [{ ...refund, marker: null }, cancel, address],
    });
    const [before, after] = container.querySelectorAll("svg path");
    expect(before).toHaveAttribute("stroke", seriesColor(theme, 0));
    expect(after).toHaveAttribute("stroke", theme.palette.error.main);
  });

  it("counts in the project's own unit", async () => {
    const runs = { one: "run", many: "runs" };
    const cards = [refund, cancel, address].map((t) => ({ ...t, units: runs }));
    renderCards({ topics: cards, ranked: cards });
    const card = screen.getByRole("button", {
      name: "Open topic: Cancel subscription",
    });
    expect(within(card).getByText("runs on Dec 1")).toBeInTheDocument();
    expect(within(card).getByLabelText(/^Runs a day: /)).toBeInTheDocument();
    // The missing tool's outcome bar and its feature request say runs too.
    const missing = screen.getByRole("button", {
      name: "Open topic: Change delivery address",
    });
    fireEvent.mouseOver(
      within(missing).getByLabelText(/^Resolved 4%/).firstChild,
    );
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Change delivery address · Resolved · 36 runs (4%)",
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Change delivery address actions" }),
    );
    fireEvent.click(
      await screen.findByRole("menuitem", { name: "Copy feature request" }),
    );
    await waitFor(() => expect(copyToClipboard).toHaveBeenCalledTimes(1));
    expect(vi.mocked(copyToClipboard).mock.calls[0][0]).toContain(
      "900 runs asked for “Change delivery address”",
    );
  });

  it("counts a new topic over the page's period where that is a long one", () => {
    const month = { ...cancel, sessions: 7400, periodDays: 30 };
    renderCards({ ranked: [refund, month, address] });
    const card = screen.getByRole("button", {
      name: "Open topic: Cancel subscription",
    });
    expect(within(card).getByText("7,400")).toBeInTheDocument();
    expect(
      within(card).getByText("sessions in this period"),
    ).toBeInTheDocument();
    expect(within(card).queryByText(/sessions on |so far today/)).toBeNull();
  });

  it("leads a new topic's card with its last whole day, not today", () => {
    const today = Date.parse(new Date().toISOString().slice(0, 10));
    const from = new Date(today - 3 * DAY).toISOString().slice(0, 10);
    const yesterday = new Date(today - DAY).toISOString().slice(0, 10);
    const fresh = { ...cancel, sparkline: days([1100, 1180, 1240, 0], from) };
    renderCards({ ranked: [refund, fresh, address] });
    const card = screen.getByRole("button", {
      name: "Open topic: Cancel subscription",
    });
    expect(within(card).getByText("1,240")).toBeInTheDocument();
    expect(
      within(card).getByText(`sessions on ${shortDay(yesterday)}`),
    ).toBeInTheDocument();
  });

  it("shows a missing tool under the selected measure", () => {
    const ended = {
      id: "ended_badly",
      label: "Ended badly",
      unit: "pct",
      higher_is_better: false,
    };
    const unmet = {
      ...address,
      measure: { value: 0.93, previous: 0.92, delta: 0.93 - 0.92 },
    };
    renderCards({ measure: ended, ranked: [refund, cancel, unmet] });
    const card = screen.getByRole("button", {
      name: "Open topic: Change delivery address",
    });
    expect(within(card).getByText("93%")).toBeInTheDocument();
    expect(within(card).getByText("ended badly")).toBeInTheDocument();
    expect(within(card).queryByText("resolved")).toBeNull();
    // One point is under the table's 5: no chip, as on its row.
    expect(within(card).queryByText(/^↑/)).toBeNull();
  });
});

describe("a side card's action and the row it marks", () => {
  // A drop sits beside the lead, so its card carries the fix to try.
  const sideDrop = () =>
    renderCards({ ranked: [cancel, refund, address], onHover: vi.fn() });

  it("offers Simulate fix on a side card whose fix can be tried", () => {
    const { onFix, onOpen } = sideDrop();
    fireEvent.click(
      screen.getByRole("button", { name: "Simulate fix: Refund status" }),
    );
    expect(onFix).toHaveBeenCalledWith(refund);
    expect(onOpen).not.toHaveBeenCalled();
    // A card with no fix to try keeps Open topic as its one action.
    expect(
      screen.queryByRole("button", {
        name: "Simulate fix: Change delivery address",
      }),
    ).toBeNull();
  });

  // Simulate fix stays the action until Simulate has tried the fix, where
  // an environment can replay the cases.
  it("keeps Simulate fix on a live lead until a run tried the fix", async () => {
    const onFixPlan = vi.fn();
    const { onFix } = renderCards({ onFixPlan });
    const button = screen.getByRole("button", { name: "Simulate fix" });
    fireEvent.mouseOver(button);
    // What the topic's Build tests step does with an environment.
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Adds up to 50 sessions as tests in your environment, to run your agent against",
    );
    fireEvent.click(button);
    expect(onFix).toHaveBeenCalledWith(refund);
    expect(screen.queryByRole("button", { name: "Fix plan" })).toBeNull();
  });

  // The design hides Simulate fix without an agent to run against: where no
  // environment can replay the cases, the cards offer the fix plan.
  it("offers the fix plan, not Simulate fix, where no environment can replay the cases", async () => {
    const onFixPlan = vi.fn();
    renderCards({
      ranked: [cancel, refund, address],
      onFixPlan,
      simulateReady: false,
    });
    expect(
      screen.queryByRole("button", { name: "Simulate fix: Refund status" }),
    ).toBeNull();
    const plan = screen.getByRole("button", {
      name: "Fix plan: Refund status",
    });
    fireEvent.mouseOver(plan);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "No environment can replay its sessions yet",
    );
    fireEvent.click(plan);
    expect(onFixPlan).toHaveBeenCalledWith(refund);
  });

  it("puts the fix plan on a live lead where nothing can be simulated", () => {
    const onFixPlan = vi.fn();
    renderCards({ onFixPlan, simulateReady: false });
    expect(screen.queryByRole("button", { name: "Simulate fix" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Fix plan" }));
    expect(onFixPlan).toHaveBeenCalledWith(refund);
  });

  it("offers no fix on a side card when the page cannot write", () => {
    renderCards({ ranked: [cancel, refund, address], onFix: undefined });
    expect(
      screen.queryByRole("button", { name: "Simulate fix: Refund status" }),
    ).toBeNull();
  });

  it("names the card under the pointer or in focus, and lets go", () => {
    const onHover = vi.fn();
    renderCards({ ranked: [cancel, refund, address], onHover });
    const card = screen.getByRole("button", {
      name: "Open topic: Refund status",
    });
    fireEvent.mouseEnter(card.parentElement);
    expect(onHover).toHaveBeenLastCalledWith("refund");
    fireEvent.mouseLeave(card.parentElement);
    expect(onHover).toHaveBeenLastCalledWith(null);
    fireEvent.focus(card);
    expect(onHover).toHaveBeenLastCalledWith("refund");
    fireEvent.blur(card);
    expect(onHover).toHaveBeenLastCalledWith(null);
  });
});

describe("Worth your attention on a saved report", () => {
  const report = {
    id: "r",
    name: "Refund status",
    sessions: 220,
    measure: { value: 0.61, previous: 0.92, delta: 0.61 - 0.92 },
    outcomes: { resolved: 134, partial: 10, escalated: 20, unresolved: 56 },
    chips: [],
    daily: [],
    sparkline: days([30, 32, 31, 29]),
    comparison: "Previous report",
  };
  it("keeps the before value, the points and no goal", () => {
    render(
      <ThemeProvider theme={theme}>
        <TopicAttention topics={[report]} measure={measure} {...handlers()} />
      </ThemeProvider>,
    );
    expect(
      screen.getByRole("heading", {
        level: 3,
        name: "Refund status · Resolution fell",
      }),
    ).toBeVisible();
    expect(screen.getByText("92% →")).toBeInTheDocument();
    expect(screen.getByText("↓ 31 pp")).toBeInTheDocument();
    expect(screen.queryByText(/^goal /)).toBeNull();
    expect(screen.queryByText("Goal")).toBeNull();
    expect(screen.getByRole("button", { name: "Simulate fix" })).toBeEnabled();
  });
});

// Once Simulate has tried a topic's fix (GET /tracer/topics/simulations/),
// its card says the result and its action is the topic's fix plan, as the
// design's changeCard and heroCard do after a simulation.
describe("a card whose fix Simulate has tried", () => {
  const tried = { topic_id: "promo", with_fix: 0.88, was: 0.61, cases: 40 };
  const promo = {
    ...refund,
    id: "promo",
    name: "Promo code not working",
    headline: "Promo code not working",
    hero: false,
    marker: null,
  };

  it("says a side card's result and offers its fix plan", () => {
    const onFixPlan = vi.fn();
    const side = { ...promo, simulation: tried };
    const { container, onFix } = renderCards({
      topics: [refund, side, cancel],
      ranked: [refund, side, cancel],
      onFixPlan,
    });
    const card = container.querySelector("[data-card-topic='promo']");
    expect(within(card).getByText("88% with fix · was 61%")).toHaveAttribute(
      "title",
      "Test run, not live",
    );
    // The card says only the result: no measure figure beside it.
    expect(within(card).queryByText("resolution rate")).toBeNull();
    expect(
      within(card).queryByRole("button", { name: /^Simulate fix/ }),
    ).toBeNull();
    fireEvent.click(
      within(card).getByRole("button", {
        name: "Fix plan: Promo code not working",
      }),
    );
    expect(onFixPlan).toHaveBeenCalledWith(side);
    expect(onFix).not.toHaveBeenCalled();
  });

  it("keeps Simulate fix on a card with no result", () => {
    const { container } = renderCards({
      topics: [refund, promo, cancel],
      ranked: [refund, promo, cancel],
      onFixPlan: vi.fn(),
    });
    const card = container.querySelector("[data-card-topic='promo']");
    expect(within(card).queryByText(/with fix/)).toBeNull();
    expect(
      within(card).getByRole("button", {
        name: "Simulate fix: Promo code not working",
      }),
    ).toBeEnabled();
  });

  // "fix 88%" beside "1,257 sessions a day · goal < 650" read as a count.
  it("words a counting lead's result as the rate it is", () => {
    const counting = {
      ...refund,
      countValue: { unit: "count", now: 1257, before: 657 },
      countGoal: 650,
      simulation: { ...tried, topic_id: "refund" },
    };
    renderCards({ topics: [counting, cancel], ranked: [counting, cancel] });
    expect(screen.getByTestId("hero-simulation")).toHaveTextContent(
      "88% of the 40 cases tried pass with the fix",
    );
    // Its chart draws the result in its own unit: the 12% of 1,257 a day
    // the fix leaves.
    const fixLine = screen.getByTestId("hero-fix-line");
    expect(Number(fixLine.getAttribute("data-value"))).toBeCloseTo(150.84);
  });

  it("draws the lead's fix after its last day, in a test zone", () => {
    renderCards({ topics: [refund, cancel], ranked: [refund, cancel] });
    // No run yet: no zone and no fix line.
    expect(screen.queryByTestId("hero-test-zone")).toBeNull();
    expect(screen.queryByTestId("hero-fix-line")).toBeNull();
    cleanup();
    const lead = { ...refund, simulation: { ...tried, topic_id: "refund" } };
    renderCards({ topics: [lead, cancel], ranked: [lead, cancel] });
    const zone = screen.getByTestId("hero-test-zone");
    const fixLine = screen.getByTestId("hero-fix-line");
    expect(Number(fixLine.getAttribute("data-value"))).toBe(0.88);
    // The zone starts where today's line ends and runs to the right edge.
    const now = screen.getByTestId("hero-line-now").getAttribute("d");
    const lastX = Number(now.trim().split(/[ ,]+/).at(-2));
    expect(Number(zone.getAttribute("x"))).toBeCloseTo(lastX);
    expect(
      Number(zone.getAttribute("x")) + Number(zone.getAttribute("width")),
    ).toBeCloseTo(600);
    expect(fixLine.getAttribute("d").startsWith(`M${lastX}`)).toBe(true);
  });

  it("draws nothing ahead of a few cases, for they say nothing of all", () => {
    const few = { ...tried, topic_id: "refund", cases: 20 };
    const lead = { ...refund, simulation: few };
    renderCards({ topics: [lead, cancel], ranked: [lead, cancel] });
    expect(screen.getByTestId("hero-simulation")).toHaveTextContent("fix 88%");
    expect(screen.queryByTestId("hero-test-zone")).toBeNull();
    expect(screen.queryByTestId("hero-fix-line")).toBeNull();
  });

  it("says the lead's result beside its goal and leads to its fix plan", () => {
    const onFixPlan = vi.fn();
    const lead = { ...refund, simulation: { ...tried, topic_id: "refund" } };
    renderCards({ topics: [lead, cancel], ranked: [lead, cancel], onFixPlan });
    expect(screen.getByTestId("hero-simulation")).toHaveTextContent("fix 88%");
    expect(screen.getByTestId("hero-simulation")).toHaveAttribute(
      "title",
      "Test run, not live: 88% with fix · was 61%, on the topic's failing cases",
    );
    expect(screen.queryByRole("button", { name: "Simulate fix" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Fix plan" }));
    expect(onFixPlan).toHaveBeenCalledWith(lead);
  });
});
