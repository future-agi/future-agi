import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const h = vi.hoisted(() => ({
  sessions: vi.fn(),
  ahead: vi.fn(),
  sight: vi.fn(),
}));

vi.mock("../../api/topicSessionsApi", () => ({
  useTopicSessions: (...args) => h.sessions(...args),
}));
vi.mock("../../../conversation/readAhead", () => ({
  useRestAhead: (scope) => (id) => ({
    onMouseEnter: () => h.ahead(scope, id),
  }),
  useSightAhead: (scope, { ids, opened }) => h.sight(scope, ids, opened),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import { found } from "src/sections/projects/TracesDrawer/reading/__tests__/conversations";
import TopicConversations from "../TopicConversations";

const range = {
  start: "2026-11-18T00:00:00.000Z",
  end: "2026-12-02T00:00:00.000Z",
};
const EXAMPLES = {
  total: 12480,
  next_cursor: null,
  rows: [
    {
      unit_id: "u1",
      started_at: "2026-11-30T10:00:00+00:00",
      outcome: "unresolved",
      chips: [
        { key: "plan", label: "Plan", value: "free" },
        { key: "region", label: "Region", value: "EU" },
      ],
      ask: "Where is my refund?",
      broke_reply: "Your refund was issued.",
      broke_turn: 2,
      summary: "",
      diagnosis: found({
        title: "Refund claimed too early",
        wanted: "The user wanted the agent to find a missing refund",
        quotes: [
          { text: "Your refund was issued.", turn: 2, broke: true },
          { text: "Where is my refund?", turn: 1, broke: false },
        ],
      }),
    },
    {
      unit_id: "u2",
      started_at: "2026-11-29T10:00:00+00:00",
      outcome: "escalated",
      chips: [],
      ask: "Cancel my plan",
      broke_reply: "I am transferring you to a person now.",
      broke_turn: 3,
      summary: "",
      tool_failed: true,
      diagnosis: found({
        title: "Handed over without a reason",
        wanted: "Cancel the plan",
        quotes: [{ text: "Cancel my plan", turn: 1, broke: false }],
      }),
    },
    {
      unit_id: "u3",
      started_at: "2026-11-28T10:00:00+00:00",
      outcome: "resolved",
      chips: [],
      ask: "Has my refund gone through?",
      broke_reply: "Yes, it reached your card on Monday.",
      broke_turn: null,
      summary: "",
      diagnosis: found({
        failure_present: false,
        wanted: "Confirm that a refund arrived",
        wanted_label: "Confirm a refund",
        quotes: [{ text: "it reached your card", turn: 1, broke: false }],
      }),
    },
  ],
};
const PAGE = {
  total: 12480,
  next_cursor: "c2",
  rows: [
    {
      unit_id: "a1",
      started_at: "2026-11-27T10:00:00+00:00",
      outcome: "resolved",
      chips: [],
      ask: "Track my parcel",
      broke_reply: "",
      broke_turn: null,
      summary: "",
    },
    {
      ...EXAMPLES.rows[0],
      unit_id: "a2",
    },
    {
      ...EXAMPLES.rows[0],
      unit_id: "a3",
      ask: "Change my address",
      diagnosis: found({ by_model: false, quotes: [] }),
    },
  ],
};

const theme = createTheme({ palette: palette("light") });

function mount(props = {}) {
  const handlers = {
    open: vi.fn(),
    onRemove: vi.fn(),
    onUndo: vi.fn(),
  };
  render(
    <ThemeProvider theme={theme}>
      <TopicConversations
        projectId="p1"
        topicId="t1"
        range={range}
        units="sessions"
        unitOne="session"
        canEdit
        {...handlers}
        {...props}
      />
    </ThemeProvider>,
  );
  return handlers;
}

// The calls for one kind of read, in order.
const callsFor = (kind) =>
  h.sessions.mock.calls.filter(([, , opts]) => opts.kind === kind);

const card = (text) => screen.getByText(text).closest("button");

beforeEach(() => {
  vi.clearAllMocks();
  h.sessions.mockImplementation((pid, topicId, opts) =>
    opts.kind === "examples"
      ? { data: EXAMPLES }
      : { data: opts.enabled === false ? undefined : PAGE },
  );
});

describe("the topic's conversation cards", () => {
  it("reads the server's three examples once, without refreshing", () => {
    mount();
    expect(h.sessions).toHaveBeenCalledWith("p1", "t1", {
      ...range,
      kind: "examples",
      refetch: false,
    });
    const section = screen.getByRole("region", { name: "Conversations" });
    expect(
      within(section).getByRole("heading", { name: "Conversations" }),
    ).toBeVisible();
    expect(screen.getByText("Refund claimed too early")).toBeVisible();
    expect(screen.getByText("Handed over without a reason")).toBeVisible();
    // Nothing broke: it is called by what the user wanted.
    expect(screen.getByText("Confirm a refund")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "All 12.5k" }),
    ).toBeInTheDocument();
  });

  // The attributes are in the reader's facts, one press away.
  it("heads a card with how it ended and its day, and no other chip", () => {
    mount();
    const first = card("Refund claimed too early");
    expect(within(first).getByText("Unresolved")).toBeInTheDocument();
    expect(within(first).getByText("Nov 30")).toBeInTheDocument();
    expect(first.querySelectorAll(".MuiChip-root")).toHaveLength(1);
  });

  it("says what broke in the reader's words, with its mark on the quote", () => {
    mount();
    const first = card("Refund claimed too early");
    // "The user wanted the agent to" is what the label says.
    expect(within(first).getByText("Find a missing refund.")).toBeVisible();
    // Red and filled only for words of the reply that broke.
    const broke = within(first).getByText("Your refund was issued.");
    expect(broke).toHaveClass("q", "red");
    expect(within(first).getByText("Where it broke:")).toBeInTheDocument();
    // An outline where they are from elsewhere.
    const other = within(card("Handed over without a reason"));
    expect(other.getByText("Cancel my plan")).toHaveClass("q");
    expect(other.getByText("Cancel my plan")).not.toHaveClass("red");
    expect(other.getByText("Quoted:")).toBeInTheDocument();
    // Nothing broke in the third: nothing is marked in it.
    expect(card("Confirm a refund").querySelector(".q")).toBeNull();
  });

  it("shows the words of a conversation no model read, and claims nothing", () => {
    const unread = { ...EXAMPLES.rows[0], diagnosis: null };
    h.sessions.mockReturnValue({ data: { total: 1, rows: [unread] } });
    mount();
    const only = card("Where is my refund?");
    expect(within(only).getByText("Last reply:")).toBeInTheDocument();
    expect(within(only).getByText("Your refund was issued.")).toBeVisible();
    expect(only.querySelector(".q")).toBeNull();
  });

  it("reads the one the mouse rests on ahead, in the page's grouping", () => {
    mount({ lens: "short" });
    fireEvent.mouseEnter(card("Refund claimed too early"));
    expect(h.ahead).toHaveBeenCalledWith(
      { projectId: "p1", lens: "short", one: "session" },
      "u1",
    );
  });

  it("reads its cards in sight ahead, but for those moved out and beside an open one", () => {
    mount({ lens: "short", moved: { u2: "edit-1" }, opened: "u1" });
    const [scope, ids, opened] = h.sight.mock.calls.at(-1);
    expect(scope).toEqual({ projectId: "p1", lens: "short", one: "session" });
    expect(ids).toContain("u1");
    expect(ids).not.toContain("u2");
    expect(opened).toBe("u1");
  });

  it("opens the reader from anywhere on the card, with what the card knows", () => {
    const { open } = mount();
    fireEvent.click(screen.getByText("Refund claimed too early"));
    expect(open).toHaveBeenCalledWith("u1", EXAMPLES.rows[0]);
    // Closing the reader finds the card again.
    expect(card("Refund claimed too early")).toHaveAttribute(
      "data-conversation",
      "u1",
    );
  });

  it("removes a conversation with an × that sits beside the card's button", () => {
    const { open, onRemove } = mount();
    const removes = screen.getAllByRole("button", {
      name: "Remove from topic",
    });
    expect(removes).toHaveLength(3);
    const [remove] = removes;
    // Its own button, never inside the one that opens the transcript.
    expect(remove.parentElement.closest("button")).toBeNull();
    expect(remove).not.toBe(card("Refund claimed too early"));
    fireEvent.click(remove);
    expect(onRemove).toHaveBeenCalledWith(EXAMPLES.rows[0]);
    expect(open).not.toHaveBeenCalled();
  });

  it("offers no × to someone who can't change topics", () => {
    mount({ canEdit: false });
    expect(
      screen.queryByRole("button", { name: "Remove from topic" }),
    ).toBeNull();
  });

  it("keeps a moved conversation as a card that says so, with Undo", () => {
    const { onUndo } = mount({ moved: { u1: "e1" } });
    expect(screen.queryByText("Refund claimed too early")).toBeNull();
    const moved = screen.getByTestId("topic-card-moved");
    expect(within(moved).getByText("Moved out")).toBeVisible();
    fireEvent.click(within(moved).getByRole("button", { name: "Undo" }));
    expect(onUndo).toHaveBeenCalledWith("u1");
  });

  it("names outcomes in the project's words", () => {
    mount({ labels: { unresolved: "Failed", escalated: "Returned" } });
    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(screen.getByText("Returned")).toBeInTheDocument();
  });

  it("shows three placeholders while loading, an error with Retry, or an empty line", () => {
    h.sessions.mockReturnValue({ isLoading: true });
    const { unmount } = render(
      <ThemeProvider theme={theme}>
        <TopicConversations
          projectId="p1"
          topicId="t1"
          range={range}
          open={vi.fn()}
        />
      </ThemeProvider>,
    );
    const section = screen.getByRole("region", { name: "Conversations" });
    expect(section.querySelectorAll(".MuiSkeleton-rounded")).toHaveLength(3);
    unmount();

    const refetch = vi.fn();
    h.sessions.mockReturnValue({ isError: true, refetch });
    mount();
    expect(screen.getByText("Could not load conversations")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: /Retry/ }));
    expect(refetch).toHaveBeenCalled();
  });

  it("says when the time range has no conversations, with no All link", () => {
    h.sessions.mockReturnValue({ data: { total: 0, rows: [] } });
    mount();
    expect(
      screen.getByText("No conversations in this time range"),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: /^All/ })).toBeNull();
  });
});

describe("every conversation of the topic", () => {
  it("reads nothing until the drawer opens, then pages twenty at a time", () => {
    mount();
    const closed = callsFor("all").every(([, , opts]) => !opts.enabled);
    expect(closed).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "All 12.5k" }));
    const drawer = screen.getByRole("dialog", { name: "All conversations" });
    expect(within(drawer).getByText("12,480 sessions")).toBeInTheDocument();
    expect(h.sessions).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.objectContaining({
        ...range,
        kind: "all",
        page_size: 20,
        words: true,
        // The texts of twenty conversations are not read again and again.
        refetch: false,
        enabled: true,
      }),
    );
    // The rows are those of the reader's own list.
    const [first, second, unread] = within(drawer)
      .getAllByRole("button")
      .filter((one) => one.classList.contains("row"));
    expect(first).toHaveTextContent("Track my parcel");
    expect(first).toHaveTextContent("Nov 27");
    // Why its reading is not there is not known: nothing is said of it.
    expect(first).not.toHaveTextContent("Not read yet");
    expect(unread).toHaveTextContent("Change my address");
    expect(unread).toHaveTextContent("Not read yet");
    expect(second).toHaveTextContent("Refund claimed too early");
    // The words that broke, plain: in a list where every row broke red would
    // say nothing.
    expect(second).toHaveTextContent("Your refund was issued.");
    expect(second.querySelector(".q")).toBeNull();
  });

  it("switches to the ones that ended badly and moves the cursor", () => {
    const { open } = mount();
    fireEvent.click(screen.getByRole("button", { name: "All 12.5k" }));
    const drawer = screen.getByRole("dialog", { name: "All conversations" });
    const bad = within(drawer).getByRole("button", { name: "Ended badly" });
    fireEvent.click(bad);
    expect(bad).toHaveAttribute("aria-pressed", "true");
    expect(h.sessions).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ kind: "ended_badly", cursor: undefined }),
    );
    fireEvent.click(within(drawer).getByRole("button", { name: "Next" }));
    expect(h.sessions).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ kind: "ended_badly", cursor: "c2" }),
    );
    fireEvent.click(within(drawer).getByRole("button", { name: "Previous" }));
    expect(h.sessions).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ kind: "ended_badly", cursor: undefined }),
    );
    fireEvent.click(within(drawer).getAllByText("Track my parcel")[0]);
    // Next then goes through those that ended badly.
    expect(open).toHaveBeenCalledWith("a1", PAGE.rows[0], {
      endedBadly: true,
    });
  });
});
