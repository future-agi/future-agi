import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  app,
  nearEnd,
  page,
  PROJECT,
  resetApp,
  serve,
  SESSION,
  showsTurns,
  TRACE,
  traceRow,
  traceRows,
  upTo,
} from "./session.fixture";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import SessionConversation from "../SessionConversation";
import SessionScreen from "../SessionScreen";
import { useTraceDrawerStore } from "../useTraceDrawerStore";

// How often each reply was drawn, by its text.
const drawn = vi.hoisted(() => new Map());
vi.mock("src/sections/common/SafeMarkdown/SafeMarkdown", async (original) => {
  const actual = await original();
  const Real = actual.MarkdownBody;
  return {
    ...actual,
    MarkdownBody: (props) => {
      // eslint-disable-next-line react/prop-types -- it only counts
      const { text } = props;
      drawn.set(text, (drawn.get(text) ?? 0) + 1);
      return <Real {...props} />;
    },
  };
});

const open = (rows, props = {}, more = {}) => {
  const server = serve({ sessions: { [SESSION(1)]: rows }, ...more });
  const view = render(
    <SessionScreen
      projectId={PROJECT}
      rowData={{ session_id: SESSION(1) }}
      {...props}
    />,
  );
  return { ...view, server };
};
const turn = (n) =>
  screen
    .getAllByTestId("session-trace")
    .find((el) => el.dataset.traceIndex === String(n - 1));
const button = (name) => screen.getByRole("button", { name });
const list = () => screen.getByRole("navigation", { name: /^Turns/ });
const attrs = (els, name) => els.map((el) => el.getAttribute(name));

beforeEach(() => {
  resetApp();
  drawn.clear();
  useTraceDrawerStore.setState({ viewType: "markdown" });
});
afterEach(() => vi.useRealTimers());

// "refund" stands in turn 1's question, in its reply ("Refund") and in turn
// 2's reply.
const REFUND = [
  traceRow(0, {
    input: "Where is my refund?",
    output: "Your Refund ships today.",
  }),
  traceRow(1, { input: "Thanks", output: "Anything else about the refund?" }),
  traceRow(2, { input: "No", output: "Bye" }),
];

describe("The words of a session", () => {
  it("stand turn by turn in their order, each side with its name", async () => {
    open(REFUND);
    await showsTurns([1, 2, 3]);
    expect(
      attrs(screen.getAllByTestId("session-trace"), "data-trace-id"),
    ).toEqual([TRACE(1), TRACE(2), TRACE(3)]);
    expect(
      screen
        .getAllByTestId("session-turn")
        .map((el) => [
          el.dataset.turnKey,
          el.dataset.role,
          within(el).getByTestId("session-turn-label").textContent,
        ]),
    ).toEqual(
      [1, 2, 3].flatMap((n) => [
        [`${TRACE(n)}:user`, "user", "User"],
        [`${TRACE(n)}:agent`, "agent", "Agent"],
      ]),
    );
    expect(within(turn(1)).getByText("Where is my refund?")).toBeVisible();
    expect(
      within(turn(2)).getByText("Anything else about the refund?"),
    ).toBeVisible();
    expect(screen.queryAllByTestId("session-search-match")).toEqual([]);
  });

  it("read a reply as Markdown, and what the user typed as it is", async () => {
    open([
      traceRow(0, { input: "**bold** and _em_", output: "# A **reply**" }),
    ]);
    await showsTurns([1]);
    const [user, agent] = screen.getAllByTestId("session-turn");
    expect(user).toHaveTextContent("**bold** and _em_");
    expect(agent.querySelector("strong")).toHaveTextContent("reply");
    expect(agent).not.toHaveTextContent("#");
  });

  it("show both sides as they were sent with Raw text, until it is switched off", async () => {
    open([
      traceRow(0, { input: "**bold** and _em_", output: "# A **reply**" }),
    ]);
    await showsTurns([1]);
    fireEvent.click(button("More"));
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Raw text" }));
    const [user, agent] = screen.getAllByTestId("session-turn");
    expect(user).toHaveTextContent("**bold** and _em_");
    expect(agent).toHaveTextContent("# A **reply**");
    expect(agent.querySelector("strong, h1")).toBeNull();
    fireEvent.click(button("Raw text is on: show Markdown again"));
    expect(
      screen.getAllByTestId("session-turn")[1].querySelector("strong"),
    ).toHaveTextContent("reply");
  });

  it("carry the full ID of each trace once", async () => {
    open(REFUND);
    await showsTurns([1, 2, 3]);
    expect(
      screen.getAllByTestId("session-trace-id").map((el) => el.textContent),
    ).toEqual([TRACE(1), TRACE(2), TRACE(3)]);
    expect(screen.getAllByText(TRACE(1))).toHaveLength(1);
  });

  it("say when a trace holds no messages, or no reply", async () => {
    open([
      traceRow(0, { input: "", output: "" }),
      traceRow(1, { output: "" }),
      traceRow(2, { output: "", run_failed: true }),
    ]);
    await showsTurns([1, 2, 3]);
    expect(turn(1)).toHaveTextContent("No messages in this trace");
    expect(turn(2)).toHaveTextContent("No reply was recorded.");
    expect(turn(2)).not.toHaveTextContent("failed");
    // Why it failed is not in what the words are read from.
    expect(turn(3)).toHaveTextContent("The run failed.");
  });

  it("of a run or a call that holds none are not said to be a session's", () => {
    const none = {
      words: { status: "ready", exchanges: [], loaded: [], total: 0 },
      shown: new Set(),
    };
    const { rerender } = render(<SessionConversation {...none} unit="call" />);
    const empty = () => screen.getByTestId("session-conversation-empty");
    expect(empty()).toHaveTextContent(/^No messages in this call$/);
    rerender(<SessionConversation {...none} unit="session" />);
    expect(empty()).toHaveTextContent("No traces in this session");
    rerender(
      <SessionConversation
        {...none}
        words={{ ...none.words, status: "waiting" }}
        unit="run"
      />,
    );
    expect(screen.getByRole("status", { name: "Loading run" })).toBeVisible();
  });

  it("say on which side only a preview is there", async () => {
    open([
      traceRow(0, {
        output: "Reply 1, cut off af",
        content_unavailable: ["output"],
      }),
      traceRow(1),
    ]);
    await showsTurns([1, 2]);
    const said = "The full message could not be loaded.";
    const [user, agent] = within(turn(1)).getAllByTestId("session-turn");
    expect(agent).toHaveTextContent("Reply 1, cut off af");
    expect(agent).toHaveTextContent(said);
    expect(user).not.toHaveTextContent(said);
    expect(turn(2)).not.toHaveTextContent(said);
  });

  it("have a quiet line over each turn: when, how long, how many tokens, the cost", async () => {
    open([
      traceRow(0, {
        metrics: { total_cost: 0.0123, total_tokens: 1234 },
        evals_metrics: {
          a: { name: "Toxicity", score: 87.5, explanation: null },
          b: { name: "Is helpful", score: 100, explanation: null },
          c: { name: "Tone", score: null, explanation: null, error: true },
          d: { name: "Groundedness", score: null, status: "running" },
          e: { name: "Passes policy", score: false },
          f: { name: "Verdict", score: "Passed" },
          g: { name: "Sentiment", score: ["positive", "neutral"] },
        },
      }),
      traceRow(1, { metrics: { total_latency_ms: 0 } }),
    ]);
    await showsTurns([1, 2]);
    expect(turn(1)).toHaveTextContent(/500 ms.*1,234 tokens.*\$0\.012/);
    [
      "Toxicity 87.5%",
      "Is helpful 100%",
      "Tone Error",
      "Groundedness Running",
      "Passes policy Fail",
      "Verdict Passed",
      "Sentiment positive, neutral",
    ].forEach((text) =>
      expect(within(turn(1)).getByText(text)).toBeInTheDocument(),
    );
    // 0 is what is sent where nothing was recorded.
    expect(turn(2)).not.toHaveTextContent(/\$|tokens|ms/);
  });

  it("are drawn once: a page that comes in draws no turn before it again", async () => {
    open(traceRows(14, (k) => ({ output: `Reply **${k + 1}**` })));
    await showsTurns(upTo(10));
    // What is asked for after the words is here as well.
    await waitFor(() => expect(app.comments.counts).toBe(true));
    await act(async () => {});
    const before = new Map(drawn);
    await nearEnd();
    await showsTurns(upTo(14));
    upTo(10).forEach((n) =>
      expect([n, drawn.get(`Reply **${n}**`)]).toEqual([
        n,
        before.get(`Reply **${n}**`),
      ]),
    );
  });

  it("fold and unfold every long reply at once", async () => {
    const long = `Begins here. ${"More words follow. ".repeat(60)}And ends.`;
    open([traceRow(0, { output: long }), traceRow(1, { output: long })]);
    await showsTurns([1, 2]);
    fireEvent.click(button("Fold replies"));
    expect(button("Show replies")).toBeVisible();
    const folded = within(turn(2)).getAllByRole("button", { expanded: false });
    expect(folded.length).toBeGreaterThan(0);
    fireEvent.click(folded.at(-1));
    expect(turn(2)).toHaveTextContent("And ends.");
    fireEvent.click(button("Show replies"));
    expect(button("Fold replies")).toBeVisible();
  });
});

describe("A selection that is copied", () => {
  it("holds the words that are folded away, and none of the page's own", async () => {
    const long = `**Begins** here. ${"More words follow. ".repeat(30)}And ends.`;
    open([
      traceRow(0, { input: "Tell me", output: long }),
      traceRow(1, { input: "And then?", output: "Nothing." }),
    ]);
    await showsTurns([1, 2]);
    fireEvent.click(button("Fold replies"));
    const talk = screen.getByTestId("session-conversation-stream");
    window.getSelection().selectAllChildren(talk);
    const setData = vi.fn();
    fireEvent.copy(talk, { clipboardData: { setData } });
    expect(setData).toHaveBeenCalledTimes(1);
    const [kind, text] = setData.mock.calls[0];
    expect(kind).toBe("text/plain");
    expect(text.split("\n").filter(Boolean)).toEqual([
      "Tell me",
      long,
      "And then?",
      "Nothing.",
    ]);
    window.getSelection().removeAllRanges();
  });
});

describe("The turns beside the words", () => {
  it("list what the user wrote with one figure, and lead there", async () => {
    open([
      traceRow(0, { input: "First thing" }),
      traceRow(1, {
        input: "Second thing",
        metrics: { total_latency_ms: 2500 },
      }),
    ]);
    await showsTurns([1, 2]);
    expect(list()).toHaveTextContent(
      /First thing.*500 ms.*Second thing.*2.5 s/,
    );
    // With the mouse the turn takes the focus, with a key the list keeps it.
    fireEvent.click(within(list()).getByText("Second thing"), { detail: 1 });
    expect(turn(2)).toHaveFocus();
    expect(turn(2)).toHaveAttribute("data-selected", "true");
    const first = within(list()).getByText("First thing").closest("button");
    first.focus();
    fireEvent.click(first);
    expect(turn(1)).toHaveAttribute("data-selected", "true");
    expect(first).toHaveFocus();
  });

  it("stand on one line of time over the words as well", async () => {
    open(traceRows(3));
    await showsTurns([1, 2, 3]);
    const bars = screen.getAllByTestId("session-timeline-bar");
    expect(attrs(bars, "data-trace-index")).toEqual(["0", "1", "2"]);
    fireEvent.click(bars[2]);
    expect(turn(3)).toHaveAttribute("data-selected", "true");
    expect(attrs(bars, "aria-pressed")).toEqual(["false", "false", "true"]);
  });

  it("are not there for a session of one trace: its facts are", async () => {
    open([traceRow(0)]);
    await showsTurns([1]);
    expect(screen.queryByTestId("session-timeline")).toBeNull();
    const about = screen.getByRole("region", { name: "About this session" });
    expect(within(about).getByText("Details")).toBeVisible();
    expect(about).toHaveTextContent(SESSION(1));
  });
});

describe("The tool calls of a turn", () => {
  const span = (id, name, start, over = {}) => ({
    observation_span: {
      id,
      name,
      observation_type: "tool",
      start_time: start,
      input: { order: "o-1" },
      output: "shipped",
      ...over,
    },
    children: [],
  });
  const details = {
    [TRACE(1)]: {
      trace: { id: TRACE(1), project: PROJECT },
      observation_spans: [
        {
          observation_span: {
            id: "root",
            name: "agent",
            observation_type: "agent",
            start_time: "2026-12-01T10:00:00Z",
          },
          children: [
            span("s2", "send_email", "2026-12-01T10:00:02Z", {
              status: "ERROR",
              status_message: "Mailbox is full",
              output: null,
            }),
            span("s1", "find_order", "2026-12-01T10:00:01Z"),
          ],
        },
      ],
    },
  };
  const rows = [
    traceRow(0, {
      tool_count: 2,
      failed_tool_count: 1,
      failed_tools: ["send_email"],
    }),
    traceRow(1),
  ];
  const readsOf = (server) =>
    server.asked.filter(({ path }) => path.startsWith("/tracer/trace/"));

  it("are said in one line, and read only once somebody opens it", async () => {
    const { server } = open(rows, {}, { details });
    await showsTurns([1, 2]);
    const line = button("2 tool calls, send_email failed");
    expect(line).toHaveAttribute("aria-expanded", "false");
    // A turn without any has no line to open.
    expect(within(turn(2)).queryByTestId("session-tool-calls")).toBeNull();
    expect(readsOf(server)).toEqual([]);

    fireEvent.click(line);
    const found = await screen.findByRole("button", { name: /find_order/ });
    expect(readsOf(server)).toHaveLength(1);
    const failed = button(/send_email.*Mailbox is full/);
    // In the order they were made.
    expect(
      found.compareDocumentPosition(failed) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    fireEvent.click(found);
    expect(found).toHaveAttribute("aria-expanded", "true");
    expect(
      screen.getByText("shipped", { selector: "pre, pre *" }),
    ).toBeVisible();

    fireEvent.click(line);
    expect(screen.queryByRole("button", { name: /find_order/ })).toBeNull();
    fireEvent.click(line);
    await screen.findByRole("button", { name: /find_order/ });
    expect(readsOf(server)).toHaveLength(1);
  });

  it("are not listed from a trace that came with only its first spans", async () => {
    const partial = {
      [TRACE(1)]: {
        ...details[TRACE(1)],
        summary: { total_spans: 3 },
        spans_truncated: true,
        trace_span_count: 1503,
      },
    };
    open(rows, {}, { details: partial });
    await showsTurns([1, 2]);
    fireEvent.click(button("2 tool calls, send_email failed"));
    expect(
      await screen.findByText(/more spans than can be listed here/),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: /find_order/ })).toBeNull();
  });

  it("say that they could not be read, and are read again", async () => {
    const { server } = open(rows, {}, { details });
    await showsTurns([1, 2]);
    const again = server.refuse(({ path }) =>
      path.startsWith("/tracer/trace/"),
    );
    fireEvent.click(button("2 tool calls, send_email failed"));
    expect(
      await screen.findByText(/Couldn't load the tool calls/),
    ).toBeVisible();
    again();
    fireEvent.click(button("Retry"));
    expect(
      await screen.findByRole("button", { name: /find_order/ }),
    ).toBeVisible();
  });
});

describe("The search in the words", () => {
  const input = () => screen.getByTestId("session-search-input");
  const type = (value) => fireEvent.change(input(), { target: { value } });
  const said = () => screen.getByTestId("session-search-count").textContent;
  const marks = () => screen.queryAllByTestId("session-search-match");
  const active = () => attrs(marks(), "data-active");
  // SearchBox waits this long after the last key.
  const WAIT = 150;
  const search = (value) => {
    type(value);
    act(() => {
      vi.advanceTimersByTime(WAIT);
    });
  };
  const begin = async (rows = REFUND) => {
    const all = open(rows);
    await showsTurns(rows.slice(0, 10).map((_, k) => k + 1));
    fireEvent.click(button("Search messages"));
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    return all;
  };

  it("opens with the focus in its field and closes back to the words", async () => {
    await begin();
    expect(input()).toHaveFocus();
    fireEvent.keyDown(input(), { key: "Escape" });
    expect(screen.queryByTestId("session-search-input")).toBeNull();
    // Space reads on, and does not open it again.
    expect(document.querySelector(".talk")).toHaveFocus();
  });

  it("counts whatever the case and marks each place, in the order one reads", async () => {
    await begin();
    // It is there before the first count, so that this one is said too.
    expect(said()).toBe("");
    search("REFUND");
    expect(said()).toBe("3 matches");
    expect(marks().map((el) => el.textContent)).toEqual([
      "refund",
      "Refund",
      "refund",
    ]);
    expect(attrs(marks(), "data-match-index")).toEqual(["0", "1", "2"]);
    expect(active()).toEqual(["false", "false", "false"]);
    expect(turn(1)).toHaveTextContent("Where is my refund?");
    // The turns say how often, in the list and on the line of time.
    expect(list()).toHaveTextContent(/Where is my refund\?.*2.*Thanks.*1/);
    expect(
      attrs(screen.getAllByTestId("session-timeline-bar"), "aria-label")[0],
    ).toMatch(/2 matches$/);
  });

  it("steps forward and back, and around", async () => {
    await begin();
    search("refund");
    const next = button("Next match");
    const back = button("Previous match");
    fireEvent.click(next);
    expect([said(), active()]).toEqual(["1 of 3", ["true", "false", "false"]]);
    fireEvent.click(next);
    fireEvent.click(next);
    expect([said(), active()]).toEqual(["3 of 3", ["false", "false", "true"]]);
    // The turn of the match is the one that is being read.
    expect(turn(2)).toHaveAttribute("data-selected", "true");
    fireEvent.click(next);
    expect(said()).toBe("1 of 3");
    expect(turn(1)).toHaveAttribute("data-selected", "true");
    fireEvent.click(back);
    expect(said()).toBe("3 of 3");
    fireEvent.keyDown(input(), { key: "Enter", shiftKey: true });
    expect(said()).toBe("2 of 3");
    fireEvent.keyDown(input(), { key: "Enter" });
    expect(said()).toBe("3 of 3");
  });

  it("begins at the last one when the first step goes back", async () => {
    await begin();
    search("refund");
    fireEvent.click(button("Previous match"));
    expect(said()).toBe("3 of 3");
  });

  it("waits until one stops typing, and a step takes what stands there", async () => {
    await begin();
    type("ref");
    expect(input()).toHaveValue("ref");
    act(() => {
      vi.advanceTimersByTime(WAIT - 1);
    });
    type("refund");
    act(() => {
      vi.advanceTimersByTime(WAIT - 1);
    });
    expect(said()).toBe("");
    fireEvent.keyDown(input(), { key: "Enter" });
    expect(said()).toBe("1 of 3");
    act(() => {
      vi.advanceTimersByTime(WAIT * 2);
    });
    expect(said()).toBe("1 of 3");
  });

  it("begins anew with other words, and ends with an empty field", async () => {
    await begin();
    search("refund");
    fireEvent.click(button("Next match"));
    search("anything");
    expect([said(), active()]).toEqual(["1 match", ["false"]]);
    search("nowhere-in-here");
    expect(said()).toBe("No matches");
    expect(button("Next match")).toBeDisabled();
    type("");
    expect(said()).toBe("");
    expect(marks()).toEqual([]);
  });

  it("goes to the turn whose trace ID was pasted", async () => {
    await begin();
    search(TRACE(2).replace(/-/g, ""));
    expect(said()).toBe("Turn 2");
    fireEvent.keyDown(input(), { key: "Enter" });
    expect(turn(2)).toHaveAttribute("data-selected", "true");
  });

  it("finds words that run across bold and code", async () => {
    await begin([
      traceRow(0, { output: "Set **the `limit` higher** now" }),
      traceRow(1),
    ]);
    search("the limit higher");
    expect(said()).toBe("1 match");
  });

  it("says how far it reaches only while that is not everything", async () => {
    const { server } = await begin(traceRows(24));
    expect(
      screen.queryByTestId("session-search-scope-notice"),
    ).toHaveTextContent("Searched 10 of 24 turns.");
    vi.useRealTimers();
    type("question 2");
    await waitFor(() => expect(said()).toBe("1 match"));
    const letGo = server.hold(page(1));
    fireEvent.click(button("Load all 24"));
    await waitFor(() =>
      expect(screen.getByTestId("session-load-all")).toBeDisabled(),
    );
    await letGo();
    // "Question 2" and those from 20 to 24.
    await waitFor(() => expect(said()).toBe("6 matches"));
    expect(screen.queryByTestId("session-search-scope-notice")).toBeNull();
  });

  it("says that tool calls are not searched, also when something else was found", async () => {
    await begin([traceRow(0, { tool_count: 1 }), traceRow(1)]);
    const note = () => screen.queryByText("Tool calls are not searched.");
    expect(note()).toBeNull();
    search("question");
    expect(said()).toBe("2 matches");
    expect(note()).toBeVisible();
    search("find_order");
    expect(note()).toBeVisible();
    // A trace's ID is no word of the conversation.
    search(TRACE(2));
    expect(note()).toBeNull();
  });

  it("says nothing of tool calls where there are none", async () => {
    await begin([traceRow(0), traceRow(1)]);
    search("question");
    expect(screen.queryByText("Tool calls are not searched.")).toBeNull();
  });
});
