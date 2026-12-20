import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const h = vi.hoisted(() => ({
  review: { data: { items: [] } },
  decide: vi.fn(),
  mini: { data: undefined },
  topics: null,
  snack: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({
  enqueueSnackbar: (...a) => h.snack(...a),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => true,
}));
vi.mock("../../../api/reviewApi", () => ({
  useTopicReview: () => h.review,
  useReviewDecision: () => ({ mutateAsync: h.decide, isPending: false }),
  useReviewMiniMap: () => h.mini,
}));
vi.mock("../../liveApi", () => ({
  useLiveRead: () =>
    h.topics ?? {
      data: {
        topics: [
          { id: "t1", name: "Track an order", sessions: 4000 },
          { id: "t2", name: "Billing", sessions: 1200 },
          { id: "t3", name: "Other", sessions: 300 },
        ],
      },
    },
}));

import ReviewDrawer from "../ReviewDrawer";
import {
  dailySpan,
  mergeTargets,
  reviewMergedText,
  reviewTotals,
  sharedSpan,
} from "../reviewModel";

const theme = createTheme({ palette: palette("light"), typography });
const UNITS = { one: "session", many: "sessions" };
const ITEM = {
  id: "r1",
  lens: "want",
  name: "Price match",
  sessions: 214,
  first_seen: "2026-12-10T00:00:00Z",
  daily: [0, 0, 3, 10, 20],
  quotes: [{ quote: "Can you match this price?" }],
  merge_suggestion: { topic_id: "t2", name: "Billing" },
};

function setup(props = {}) {
  const onClose = vi.fn();
  render(
    <ThemeProvider theme={theme}>
      <ReviewDrawer projectId="p1" units={UNITS} onClose={onClose} {...props} />
    </ThemeProvider>,
  );
  return { onClose };
}

beforeEach(() => {
  vi.clearAllMocks();
  h.topics = null;
  h.review = { data: { items: [ITEM] } };
  h.mini = {
    data: {
      points: [
        { x: 0, y: 0, cls: "bg" },
        { x: 1, y: 1, cls: "island" },
        { x: 2, y: 0.5, cls: "target" },
      ],
      island: { centroid: [1, 1], radius: 0.2 },
      target: { centroid: [2, 0.5], radius: 0.3, topic_id: "t2", name: "B" },
      caption: "Sits next to Billing · 1,180 sessions",
      bounds: { min: [0, 0], max: [2, 1] },
    },
  };
  h.decide.mockResolvedValue({ topic_id: "t9" });
});

describe("Review new topics", () => {
  it("counts what waits, and shows each suggestion with where it sits", () => {
    setup();
    expect(
      screen.getByRole("dialog", { name: "Review new topics (1)" }),
    ).toBeVisible();
    expect(screen.getByText("1 new · 214 sessions")).toBeVisible();
    expect(screen.getByText("Price match")).toBeVisible();
    expect(screen.getByText("“Can you match this price?”")).toBeVisible();
    expect(
      screen.getByRole("img", {
        name: "Sits next to Billing · 1,180 sessions",
      }),
    ).toBeInTheDocument();
  });

  it("names the merge target on the mini-map and shows a card on hover", async () => {
    setup();
    const map = screen.getByRole("img", {
      name: "Sits next to Billing · 1,180 sessions",
    });
    expect(map.querySelector("text")).toHaveTextContent("B");
    fireEvent.mouseOver(screen.getByTestId("mini-map-island"));
    const card = await screen.findByRole("tooltip");
    expect(card).toHaveTextContent("Price match");
    expect(card).toHaveTextContent("214 sessions · since");
    expect(card).toHaveTextContent("“Can you match this price?”");
  });

  it("merges into a topic picked from a list with the suggested one first", async () => {
    setup();
    fireEvent.click(screen.getByRole("button", { name: "Merge into" }));
    expect(screen.getByText("Suggested")).toBeVisible();
    expect(screen.getByText("All topics")).toBeVisible();
    fireEvent.change(screen.getByRole("textbox", { name: "Find a topic" }), {
      target: { value: "track" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^Track an order/ }));
    await waitFor(() => expect(h.decide).toHaveBeenCalled());
    expect(h.decide).toHaveBeenCalledWith({
      projectId: "p1",
      itemId: "r1",
      action: "merge",
      into: "t1",
      name: null,
    });
  });

  // The drawer is modal: a toast's Undo would sit behind it, out of reach
  // of the keyboard, so the drawer says it in its own body, with Undo.
  it("ignores a suggestion with an Undo inside the drawer, which reopens it", async () => {
    setup();
    fireEvent.click(screen.getByRole("button", { name: "Ignore" }));
    const note = await screen.findByRole("status");
    expect(note).toHaveTextContent(
      "Ignored “Price match”. Its sessions stay under Other, and it will not be suggested again unless it doubles.",
    );
    const undo = screen.getByRole("button", { name: "Undo" });
    expect(undo).toHaveFocus();
    fireEvent.click(undo);
    await waitFor(() =>
      expect(h.decide).toHaveBeenLastCalledWith(
        expect.objectContaining({ itemId: "r1", action: "reopen" }),
      ),
    );
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
    expect(h.snack).not.toHaveBeenCalled();
  });

  it("says All caught up when nothing waits", () => {
    h.review = { data: { items: [] } };
    setup();
    expect(screen.getByText("All caught up")).toBeVisible();
  });

  it("scrolls to the suggestion it was opened from and marks it", async () => {
    const scroll = vi.fn();
    window.HTMLElement.prototype.scrollIntoView = scroll;
    setup({ focusId: "r1" });
    await waitFor(() => expect(scroll).toHaveBeenCalled());
  });

  // The cards grow as their mini-maps land: the scroll and the mark wait
  // for the focused card's, so the mark is seen where the card settles.
  it("waits for the focused card's mini-map before it scrolls and marks", async () => {
    const scroll = vi.fn();
    window.HTMLElement.prototype.scrollIntoView = scroll;
    h.mini = { isLoading: true, data: undefined };
    const view = render(
      <ThemeProvider theme={theme}>
        <ReviewDrawer
          projectId="p1"
          units={UNITS}
          focusId="r1"
          onClose={vi.fn()}
        />
      </ThemeProvider>,
    );
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(scroll).not.toHaveBeenCalled();
    h.mini = { isLoading: false, data: undefined };
    view.rerender(
      <ThemeProvider theme={theme}>
        <ReviewDrawer
          projectId="p1"
          units={UNITS}
          focusId="r1"
          onClose={vi.fn()}
        />
      </ThemeProvider>,
    );
    await waitFor(() => expect(scroll).toHaveBeenCalled());
  });

  it("says it is reading every topic in Merge into, not that none match", () => {
    h.topics = { isLoading: true, data: undefined };
    setup();
    fireEvent.click(screen.getByRole("button", { name: "Merge into" }));
    expect(screen.getByText("Suggested")).toBeVisible();
    fireEvent.change(screen.getByRole("textbox", { name: "Find a topic" }), {
      target: { value: "refund" },
    });
    expect(screen.getByText("Reading all topics…")).toBeVisible();
    expect(screen.queryByText("No matching topic")).toBeNull();
  });

  // The design's add and merge toasts carry "Open topic".
  it("offers Open topic on the add toast, for the topic the server made", async () => {
    const onOpenTopic = vi.fn();
    setup({ onOpenTopic });
    fireEvent.click(screen.getByRole("button", { name: "Add topic" }));
    await waitFor(() => expect(h.snack).toHaveBeenCalled());
    const [message, options] = h.snack.mock.calls[0];
    expect(message).toBe(
      "Added “Price match” to What users want · sorting 30 days",
    );
    const toast = render(options.action("k1"));
    fireEvent.click(toast.getByRole("button", { name: "Open topic" }));
    expect(onOpenTopic).toHaveBeenCalledWith("t9", "want");
  });

  it("offers Open topic on the merge toast, for the topic merged into", async () => {
    const onOpenTopic = vi.fn();
    setup({ onOpenTopic });
    fireEvent.click(screen.getByRole("button", { name: "Merge into" }));
    fireEvent.click(screen.getByRole("button", { name: /^Track an order/ }));
    await waitFor(() => expect(h.snack).toHaveBeenCalled());
    const [message, options] = h.snack.mock.calls[0];
    expect(message).toMatch(/^Merged “Price match” into “Track an order”/);
    const toast = render(options.action("k1"));
    fireEvent.click(toast.getByRole("button", { name: "Open topic" }));
    expect(onOpenTopic).toHaveBeenCalledWith("t1", "want");
  });

  it("says nothing more on the toast when no topic can be opened", async () => {
    setup();
    fireEvent.click(screen.getByRole("button", { name: "Add topic" }));
    await waitFor(() => expect(h.snack).toHaveBeenCalled());
    expect(h.snack.mock.calls[0][1].action).toBeUndefined();
  });

  it("draws the days the bars cover once, above the cards", () => {
    h.review = { data: { items: [{ ...ITEM, daily_end: "2026-12-17" }] } };
    setup();
    const days = screen.getByTestId("review-days");
    expect(days).toHaveTextContent("Dec 13");
    expect(days).toHaveTextContent("Dec 17");
    expect(
      screen.getByRole("img", {
        name: "Sessions a day, Dec 13 to Dec 17: 0, 0, 3, 10, 20",
      }),
    ).toBeInTheDocument();
  });

  // A card keeps its height while its mini-map loads, so the one scrolled
  // to stays in view once the maps are in.
  it("keeps the caption line while a mini-map loads", () => {
    h.mini = { isLoading: true };
    setup();
    expect(screen.getByTestId("review-mini-map-loading")).toBeInTheDocument();
  });
});

describe("reviewModel", () => {
  it("adds up what waits and lists merge targets, the suggested one first", () => {
    expect(reviewTotals([ITEM, { ...ITEM, sessions: 6 }])).toEqual({
      count: 2,
      sessions: 220,
    });
    const topics = [
      { id: "t1", name: "Track an order" },
      { id: "t2", name: "Billing" },
      { id: "t3", name: "Other" },
    ];
    const { suggested, others } = mergeTargets(ITEM, topics);
    expect(suggested).toEqual({ id: "t2", name: "Billing" });
    expect(others.map((t) => t.id)).toEqual(["t1"]);
    expect(mergeTargets(ITEM, topics, "track").suggested).toBeNull();
  });

  it("names the first and last day a suggestion's daily counts cover", () => {
    const daily = Array.from({ length: 14 }, (_, i) => i);
    expect(dailySpan({ daily, daily_end: "2026-12-17" })).toEqual({
      first: "Dec 4",
      last: "Dec 17",
    });
    expect(dailySpan({ daily, daily_end: null })).toBeNull();
    expect(dailySpan({ daily: [], daily_end: "2026-12-17" })).toBeNull();
    const a = { daily, daily_end: "2026-12-17" };
    expect(sharedSpan([a, { ...a }])).toEqual({
      first: "Dec 4",
      last: "Dec 17",
    });
    expect(sharedSpan([a, { ...a, daily_end: "2026-12-16" }])).toBeNull();
    expect(sharedSpan([])).toBeNull();
  });

  // "Its 1 calls move there" read wrong: one unit is counted in the singular.
  it("says how many units a merge moves, one or many", () => {
    const units = { one: "call", many: "calls" };
    const topic = { name: "Book an appointment" };
    const one = reviewMergedText({ name: "Records", sessions: 1 }, topic, units);
    const many = reviewMergedText({ name: "Lab", sessions: 12 }, topic, units);
    expect(one).toBe(
      "Merged “Records” into “Book an appointment”. Its 1 call moves there after the next sort run, in about 10 minutes.",
    );
    expect(many).toBe(
      "Merged “Lab” into “Book an appointment”. Its 12 calls move there after the next sort run, in about 10 minutes.",
    );
  });
});
