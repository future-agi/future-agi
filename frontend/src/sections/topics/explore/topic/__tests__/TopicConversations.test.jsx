import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const h = vi.hoisted(() => ({ sessions: vi.fn() }));

vi.mock("../../api/topicSessionsApi", () => ({
  useTopicSessions: (...args) => h.sessions(...args),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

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
    expect(screen.getByText("Where is my refund?")).toBeVisible();
    expect(screen.getByText("Cancel my plan")).toBeVisible();
    expect(screen.getByText("Has my refund gone through?")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "All 12.5k" }),
    ).toBeInTheDocument();
  });

  it("shows at most two chips: the outcome and one attribute naming them all", () => {
    mount();
    const first = card("Where is my refund?");
    expect(within(first).getByText("Unresolved")).toBeInTheDocument();
    expect(
      within(first).getByText("free").closest(".MuiChip-root"),
    ).toHaveAttribute("title", "Plan: free · Region: EU");
    expect(within(first).queryByText("EU")).toBeNull();
    expect(first.querySelectorAll(".MuiChip-root")).toHaveLength(2);
  });

  it("tints the reply where a conversation broke, and shows the last reply otherwise", () => {
    mount();
    // The tint's tooltip says why it broke there, as the design's does.
    expect(
      screen
        .getByText("Your refund was issued.")
        .closest("[title='Broke here: this reply did not do what was asked']"),
    ).not.toBeNull();
    // A tool reply in it said the step did not happen: the transcript's
    // reason, not the generic one.
    expect(
      screen
        .getByText("I am transferring you to a person now.")
        .closest(
          "[title='Broke here: the agent said it was done, but the tool reply says otherwise']",
        ),
    ).not.toBeNull();
    const resolved = screen.getByText("Yes, it reached your card on Monday.");
    expect(resolved).toBeVisible();
    expect(resolved.closest("[title^='Broke here']")).toBeNull();
    expect(
      within(card("Has my refund gone through?")).getByText("Last reply:"),
    ).toBeInTheDocument();
    expect(screen.getAllByTitle(/^Broke here/)).toHaveLength(2);
  });

  it("opens the transcript from anywhere on the card", () => {
    const { open } = mount();
    fireEvent.click(screen.getByText("Where is my refund?"));
    expect(open).toHaveBeenCalledWith("u1");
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
    expect(remove).not.toBe(card("Where is my refund?"));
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
    expect(screen.queryByText("Where is my refund?")).toBeNull();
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
        enabled: true,
      }),
    );
    expect(within(drawer).getByText("Track my parcel")).toBeInTheDocument();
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
    fireEvent.click(within(drawer).getByText("Track my parcel"));
    expect(open).toHaveBeenCalledWith("a1");
  });
});
