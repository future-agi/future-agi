import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/copyToClipboard", () => ({
  copyToClipboard: vi.fn(async () => true),
}));

import { enqueueSnackbar } from "notistack";
import { copyToClipboard } from "src/utils/copyToClipboard";
import TopicAttention from "../TopicAttention";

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
  render(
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
  return calls;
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
    // The title already says it dropped.
    expect(screen.queryByText("Got worse")).toBeNull();
    expect(screen.getByRole("button", { name: "Simulate fix" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Why it dropped" }));
    expect(onWhy).toHaveBeenCalledWith(refund);
  });

  it("shows a new topic's last day as a count over its daily bars", () => {
    renderCards();
    const card = screen.getByRole("button", {
      name: "Open topic: Cancel subscription",
    });
    expect(within(card).getByText("1,240")).toBeInTheDocument();
    expect(within(card).getByText("sessions on Dec 1")).toBeInTheDocument();
    expect(within(card).getByText("New")).toBeInTheDocument();
    // The bars start on the first day it was seen.
    expect(
      within(card).getByLabelText(
        "Sessions a day: 1,100, 1,180, 1,200, 1,210, 1,230, 1,240",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Cancel subscription actions" }),
    ).toBeNull();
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
      "Feature request: Change delivery address",
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Feature request copied", {
        variant: "success",
      }),
    );
    // The menu sits beside the card, so it never opens the topic.
    expect(onOpen).not.toHaveBeenCalled();
  });

  it.each(["new", "unmet", "cost", "mix_changed"])(
    "offers no simulation when the lead's change is %s",
    (kind) => {
      renderCards({ ranked: [{ ...refund, kind }] });
      expect(screen.queryByRole("button", { name: "Simulate fix" })).toBeNull();
      expect(
        screen.getByRole("button", { name: "Open topic" }),
      ).toBeInTheDocument();
    },
  );

  it("falls back to the topics themselves when there are no server cards", () => {
    renderCards({ ranked: [] });
    expect(
      screen.getByRole("region", { name: "Worth your attention" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.getAllByRole("heading", { level: 3 })).toHaveLength(1);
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
