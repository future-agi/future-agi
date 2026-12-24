import { createRef } from "react";
import type { ComponentProps, ComponentType, ReactElement } from "react";
import {
  afterAll,
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

import type { SessionTraceRow } from "../sessionModel";

// The trace-detail read (GET /tracer/trace/{id}/), keyed by trace id. Both
// SessionToolCalls and the conversation's "Open trace" project resolver use it;
// a null trace id is a disabled read, as in the real hook (`enabled: !!traceId`).
const traceDetail = vi.hoisted(() => {
  const store = {
    results: new Map<string, unknown>(),
    loading: false,
    error: false,
    refetch: vi.fn(),
  };
  const hook = vi.fn(
    (traceId: string | null, _options?: { projectId?: string }) => {
      const enabled = Boolean(traceId);
      const loading = enabled && store.loading;
      const error = enabled && !loading && store.error;
      const success = enabled && !loading && !error;
      let status = "pending";
      if (error) status = "error";
      else if (success) status = "success";
      return {
        data: success && traceId ? store.results.get(traceId) : undefined,
        isLoading: loading,
        isPending: !enabled || loading,
        isFetching: loading,
        isError: error,
        isSuccess: success,
        status,
        refetch: store.refetch,
      };
    },
  );
  return { store, hook };
});
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: traceDetail.hook,
}));

// The existing trace detail drawer: records each render's props.
const traceDrawer = vi.hoisted(() => ({
  props: [] as Array<Record<string, unknown>>,
}));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: (props: Record<string, unknown>) => {
    traceDrawer.props.push(props);
    return props.open ? (
      <div
        data-testid="trace-detail-drawer"
        data-trace-id={String(props.traceId)}
      />
    ) : null;
  },
}));

// The session query, only for the TracesDrawer "Load all traces" cases below:
// the first page is already loaded and fetchNextPage resolves observer results.
const sessionQuery = vi.hoisted(() => ({
  rows: [] as Array<Record<string, unknown>>,
  hasNext: false,
  fetchNext:
    vi.fn<(options?: { cancelRefetch?: boolean }) => Promise<unknown>>(),
}));
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useInfiniteQuery: () => ({
    data: {
      pages: [
        {
          data: {
            result: {
              response: sessionQuery.rows,
              next: sessionQuery.hasNext,
              session_metadata: {},
            },
          },
        },
      ],
      pageParams: [0],
    },
    isPlaceholderData: false,
    isLoading: false,
    isFetching: false,
    isFetchingNextPage: false,
    hasNextPage: sessionQuery.hasNext,
    isError: false,
    refetch: vi.fn(),
    fetchNextPage: sessionQuery.fetchNext,
  }),
}));

// TracesDrawer's other children are not under test here.
vi.mock("../Header", () => ({ default: () => null }));
vi.mock("../Filters", () => ({ default: () => null }));
vi.mock("../SessionEvalsList", () => ({ default: () => null }));
vi.mock("src/components/InlineAnnotator", () => ({ default: () => null }));
// Icons render as a span recording which icon and which colour they were given,
// so the role-neutrality test can compare the User and Agent icons.
vi.mock("src/components/iconify", () => ({
  default: ({ icon, sx }: { icon?: string; sx?: { color?: string } }) => (
    <span data-testid="iconify" data-icon={icon} data-color={sx?.color ?? ""} />
  ),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace-1" }),
}));

import SessionConversation from "../SessionConversation";
import TracesDrawerJs from "../TracesDrawer";
import {
  resetTraceDrawerStore,
  useTraceDrawerStore,
} from "../useTraceDrawerStore";
import { MAX_LOADED_TRACES } from "../sessionView";

// TracesDrawer is JS with propTypes only; type its props loosely.
const TracesDrawer = TracesDrawerJs as unknown as ComponentType<
  Record<string, unknown>
>;

type ConversationProps = ComponentProps<typeof SessionConversation>;

// jsdom has no scrollIntoView; record which element asked to be scrolled to,
// and with which options.
const scrolled: Element[] = [];
const scrolledArgs: Array<boolean | ScrollIntoViewOptions | undefined> = [];
const originalScrollIntoView = Element.prototype.scrollIntoView;
afterAll(() => {
  Element.prototype.scrollIntoView = originalScrollIntoView;
});

beforeEach(() => {
  scrolled.length = 0;
  scrolledArgs.length = 0;
  Element.prototype.scrollIntoView = function scrollIntoView(
    this: Element,
    arg?: boolean | ScrollIntoViewOptions,
  ) {
    scrolled.push(this);
    scrolledArgs.push(arg);
  };
  traceDetail.hook.mockClear();
  traceDetail.store.results.clear();
  traceDetail.store.loading = false;
  traceDetail.store.error = false;
  traceDetail.store.refetch.mockReset();
  traceDrawer.props = [];
  sessionQuery.rows = [];
  sessionQuery.hasNext = false;
  sessionQuery.fetchNext.mockReset();
  resetTraceDrawerStore();
});

const withProviders = (ui: ReactElement) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
};

const T0 = "0a1b2c3d4e5f60718293a4b5c6d7e8f9";
const T1 = "1a1b2c3d4e5f60718293a4b5c6d7e8f9";
const T2 = "2a1b2c3d4e5f60718293a4b5c6d7e8f9";

const row = (
  traceId: string,
  input: unknown,
  output: unknown,
  startTime: string | null,
  latencyMs = 500,
): SessionTraceRow => ({
  trace_id: traceId,
  input,
  output,
  system_metrics: { start_time: startTime, total_latency_ms: latencyMs },
});

// Three traces two seconds apart, in the session query's start-time order.
// "refund" appears in t0's user turn, t0's agent turn ("Refund") and t1's
// agent turn: three case-insensitive matches in reading order.
const ROWS: SessionTraceRow[] = [
  row(
    T0,
    "Where is my refund?",
    "Your Refund ships today.",
    "2026-12-01T10:00:00Z",
  ),
  row(
    T1,
    "Thanks",
    "Anything else about the refund?",
    "2026-12-01T10:00:02Z",
  ),
  row(T2, "No", "Bye", "2026-12-01T10:00:04Z"),
];

const renderConversation = (overrides: Partial<ConversationProps> = {}) => {
  const props: ConversationProps = {
    traces: ROWS,
    loading: false,
    loaded: true,
    isFetchingNextPage: false,
    hasNextPage: false,
    loadingAll: false,
    onLoadAll: vi.fn(),
    error: false,
    onRetry: vi.fn(),
    activeSessionId: "session-1",
    projectId: "p-1",
    scrollRef: createRef<HTMLDivElement>(),
    ...overrides,
  };
  const view = withProviders(<SessionConversation {...props} />);
  return { ...view, props };
};

const section = (traceId: string) => {
  const found = screen
    .getAllByTestId("session-trace")
    .find((el) => el.getAttribute("data-trace-id") === traceId);
  if (!found) throw new Error(`no section for ${traceId}`);
  return found;
};

const typeQuery = (value: string) =>
  fireEvent.change(screen.getByTestId("session-search-input"), {
    target: { value },
  });

// SessionConversation's search debounce (SEARCH_DEBOUNCE_MS there).
const SEARCH_DEBOUNCE_MS = 150;

// Types a query and lets the search debounce run out. Only for tests under
// fake timers; the TracesDrawer cases type and then await the result.
const searchFor = (value: string) => {
  typeQuery(value);
  act(() => {
    vi.advanceTimersByTime(SEARCH_DEBOUNCE_MS);
  });
};

// The search debounce runs on these; nothing else in the view needs faking.
const withSearchTimers = () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  });
  afterEach(() => {
    vi.useRealTimers();
  });
};

const countText = () =>
  screen.queryByTestId("session-search-count")?.textContent?.trim() ?? "";

const marks = () => screen.queryAllByTestId("session-search-match");

const activeFlags = () => marks().map((el) => el.getAttribute("data-active"));

const TOOL_DETAIL = {
  observation_spans: [
    {
      observation_span: {
        id: "root",
        name: "agent",
        observation_type: "agent",
        start_time: "2026-12-01T10:00:00Z",
      },
      children: [
        {
          observation_span: {
            id: "span-send",
            name: "send_email",
            observation_type: "tool",
            start_time: "2026-12-01T10:00:02Z",
            input: { to: "customer" },
            output: null,
          },
          children: [],
        },
        {
          observation_span: {
            id: "span-lookup",
            name: "lookup_order",
            observation_type: "tool",
            start_time: "2026-12-01T10:00:01Z",
            input: { order_id: "o-1" },
            output: "shipped",
          },
          children: [],
        },
      ],
    },
  ],
};

describe("SessionConversation", () => {
  it("renders the traces in order, each with its User and Agent turns", () => {
    renderConversation();

    expect(screen.getByTestId("session-conversation")).toBeInTheDocument();
    const sections = screen.getAllByTestId("session-trace");
    expect(sections.map((el) => el.getAttribute("data-trace-id"))).toEqual([
      T0,
      T1,
      T2,
    ]);
    expect(sections.map((el) => el.getAttribute("data-trace-index"))).toEqual([
      "0",
      "1",
      "2",
    ]);

    const turns = screen.getAllByTestId("session-turn");
    expect(
      turns.map((el) => [
        el.getAttribute("data-turn-key"),
        el.getAttribute("data-role"),
        within(el).getByTestId("session-turn-label").textContent?.trim(),
      ]),
    ).toEqual([
      [`${T0}:user`, "user", "User"],
      [`${T0}:agent`, "agent", "Agent"],
      [`${T1}:user`, "user", "User"],
      [`${T1}:agent`, "agent", "Agent"],
      [`${T2}:user`, "user", "User"],
      [`${T2}:agent`, "agent", "Agent"],
    ]);
    // Each turn sits in its own trace's section.
    expect(within(section(T1)).getAllByTestId("session-turn")).toHaveLength(2);
    // Markdown mode (the store default) shows each message once, as itself,
    // in the markdown renderer's paragraph.
    const userMessage = within(turns[0]).getByText("Where is my refund?");
    expect(userMessage).toBeVisible();
    expect(userMessage.tagName).toBe("P");
    expect(within(turns[3]).getByText("Anything else about the refund?")).toBeVisible();
    expect(marks()).toHaveLength(0);
  });

  it("renders each message verbatim as plain text in raw mode, with no markdown and no marks", () => {
    act(() => {
      useTraceDrawerStore.setState({ viewType: "raw" });
    });
    const MARKDOWN_ID = "3a1b2c3d4e5f60718293a4b5c6d7e8f9";
    const markdownInput = "**bold** and _em_";
    const markdownOutput = "# Heading";
    renderConversation({
      traces: [
        ...ROWS,
        row(MARKDOWN_ID, markdownInput, markdownOutput, "2026-12-01T10:00:06Z"),
      ],
    });

    const turns = screen.getAllByTestId("session-turn");
    expect(turns).toHaveLength(8);
    const texts = [
      "Where is my refund?",
      "Your Refund ships today.",
      "Thanks",
      "Anything else about the refund?",
      "No",
      "Bye",
      markdownInput,
      markdownOutput,
    ];
    turns.forEach((turn, i) => {
      // The message is one plain-text block holding exactly the message.
      const body = within(turn).getByText(texts[i], { exact: true });
      expect(body.tagName).toBe("DIV");
      expect(body.textContent).toBe(texts[i]);
      // No markdown paragraph, heading or emphasis: the only <p> is the label.
      expect(
        turn.querySelectorAll(
          "p:not([data-testid='session-turn-label']), h1, strong, em",
        ),
      ).toHaveLength(0);
    });
    expect(marks()).toHaveLength(0);
  });

  it("renders the stored text in markdown mode: code keeps its indentation, ' - ' stays prose", () => {
    const CODE_ID = "4a1b2c3d4e5f60718293a4b5c6d7e8f9";
    renderConversation({
      traces: [
        row(
          CODE_ID,
          "Is 10 - 3 = 7?",
          "```python\ndef add(a, b):\n    # sum two numbers\n    return a + b\n```",
          "2026-12-01T10:00:00Z",
        ),
      ],
    });

    const [userTurn, agentTurn] = screen.getAllByTestId("session-turn");
    expect(userTurn.querySelector("li")).toBeNull();
    expect(within(userTurn).getByText("Is 10 - 3 = 7?")).toBeVisible();
    const code = agentTurn.querySelector("pre code");
    expect(code).not.toBeNull();
    expect(code?.textContent).toContain("    # sum two numbers");
    expect(code?.textContent).toContain("    return a + b");
    expect(agentTurn.querySelector("h1")).toBeNull();
  });

  it("styles User and Agent turns alike: roles carry a label and an icon, not a colour", () => {
    renderConversation();
    const [user, agent] = screen.getAllByTestId("session-turn");
    expect(user).toHaveAttribute("data-role", "user");
    expect(agent).toHaveAttribute("data-role", "agent");

    // The card: one style for both roles.
    expect(agent.className).toBe(user.className);
    const userStyle = getComputedStyle(user);
    const agentStyle = getComputedStyle(agent);
    expect(agentStyle.backgroundColor).toBe(userStyle.backgroundColor);
    expect(agentStyle.color).toBe(userStyle.color);
    expect(agentStyle.borderTopColor).toBe(userStyle.borderTopColor);

    // The label: different words, one style.
    const userLabel = within(user).getByTestId("session-turn-label");
    const agentLabel = within(agent).getByTestId("session-turn-label");
    expect(userLabel).toHaveTextContent("User");
    expect(agentLabel).toHaveTextContent("Agent");
    expect(agentLabel.className).toBe(userLabel.className);
    expect(getComputedStyle(agentLabel).color).toBe(
      getComputedStyle(userLabel).color,
    );

    // The icon: exactly one per turn, a different glyph, the same neutral colour.
    const userIcons = within(user).getAllByTestId("iconify");
    const agentIcons = within(agent).getAllByTestId("iconify");
    expect(userIcons).toHaveLength(1);
    expect(agentIcons).toHaveLength(1);
    expect(userIcons[0]).toHaveAttribute("data-icon", "solar:user-linear");
    expect(agentIcons[0]).toHaveAttribute("data-icon", "solar:cpu-bolt-linear");
    expect(userIcons[0]).toHaveAttribute("data-color", "text.secondary");
    expect(agentIcons[0]).toHaveAttribute("data-color", "text.secondary");
  });

  it("renders each trace's full id exactly once and nowhere else", () => {
    renderConversation();
    for (const id of [T0, T1, T2]) {
      const shown = screen.getAllByText(id, { exact: true });
      expect(shown).toHaveLength(1);
      expect(shown[0]).toHaveAttribute("data-testid", "session-trace-id");
      expect(within(section(id)).getByTestId("session-trace-id")).toBe(shown[0]);
    }
  });

  it("says when a trace has no messages", () => {
    renderConversation({
      traces: [...ROWS, row("3a1b2c3d", "", "", "2026-12-01T10:00:06Z")],
    });
    expect(
      within(section("3a1b2c3d")).getByTestId("session-trace-empty"),
    ).toHaveTextContent("No messages in this trace");
    expect(within(section("3a1b2c3d")).queryAllByTestId("session-turn")).toHaveLength(0);
  });

  describe("per-trace details", () => {
    const DETAILED = {
      ...row(T0, "Where is my refund?", "Today.", "2026-12-01T10:00:00Z"),
      system_metrics: {
        start_time: "2026-12-01T10:00:00Z",
        total_latency_ms: 500,
        total_cost: 0.0123,
        total_tokens: 1234,
        user_id: "user-42",
      },
      evals_metrics: {
        "cfg-1": { name: "Toxicity", score: 87.5, explanation: null },
        "cfg-2": { name: "Is helpful", score: 100, explanation: null },
        "cfg-3": { name: "Tone", score: null, explanation: null, error: true },
        "cfg-4": {
          name: "Groundedness",
          score: null,
          explanation: null,
          status: "running",
        },
        "cfg-5": { name: "Passes policy", score: false },
        "cfg-6": { name: "Verdict", score: "Passed" },
      },
    } as SessionTraceRow;
    // The backend's defaults for a trace without cost, tokens or evals.
    const BARE = {
      ...row(T1, "Thanks", "Bye", "2026-12-01T10:00:02Z"),
      system_metrics: {
        start_time: "2026-12-01T10:00:02Z",
        total_latency_ms: 300,
        total_cost: 0,
        total_tokens: 0,
        user_id: null,
      },
      evals_metrics: {},
    } as SessionTraceRow;

    it("shows each trace's cost, tokens, user and eval results under its header", () => {
      renderConversation({ traces: [DETAILED, BARE] });
      const details = within(section(T0)).getByTestId("session-trace-details");
      expect(within(details).getByTestId("session-trace-cost")).toHaveTextContent(
        "Cost $0.0123",
      );
      expect(
        within(details).getByTestId("session-trace-tokens"),
      ).toHaveTextContent("1,234 tokens");
      expect(within(details).getByTestId("session-trace-user")).toHaveTextContent(
        "User user-42",
      );
      expect(
        within(details)
          .getAllByTestId("session-trace-eval")
          .map((el) => el.textContent),
      ).toEqual([
        "Toxicity: 87.5%",
        "Is helpful: 100%",
        "Tone: Error",
        "Groundedness: Running",
        "Passes policy: Fail",
        "Verdict: Passed",
      ]);
      // The details are not part of the conversation's turns.
      for (const turn of within(section(T0)).getAllByTestId("session-turn")) {
        expect(within(turn).queryByTestId("session-trace-details")).toBeNull();
      }
    });

    it("leaves out zero cost and tokens, a missing user and an empty eval list", () => {
      renderConversation({ traces: [DETAILED, BARE] });
      expect(
        within(section(T1)).queryByTestId("session-trace-details"),
      ).toBeNull();
      expect(within(section(T1)).queryByText(/\$0/)).toBeNull();
      expect(within(section(T1)).queryByText(/tokens/)).toBeNull();
    });

    it("shows no details row for rows without the extra fields", () => {
      renderConversation();
      expect(screen.queryAllByTestId("session-trace-details")).toHaveLength(0);
    });
  });

  it("forks the infinite-scroll ref onto the stream", () => {
    const scrollRef = createRef<HTMLDivElement>();
    renderConversation({ scrollRef });
    expect(scrollRef.current).toBe(
      screen.getByTestId("session-conversation-stream"),
    );
  });

  describe("search", () => {
    withSearchTimers();

    it("counts case-insensitive matches and marks them without scrolling", () => {
      renderConversation();
      // The live region is mounted, empty, before any query so the first
      // count is announced.
      expect(screen.getByTestId("session-search-count")).toHaveAttribute(
        "aria-live",
        "polite",
      );
      expect(countText()).toBe("");

      searchFor("REFUND");

      expect(countText()).toMatch(/^3 matches$/);
      expect(marks()).toHaveLength(3);
      expect(marks().map((el) => el.tagName)).toEqual(["MARK", "MARK", "MARK"]);
      expect(marks().map((el) => el.textContent)).toEqual([
        "refund",
        "Refund",
        "refund",
      ]);
      expect(marks().map((el) => el.getAttribute("data-match-index"))).toEqual([
        "0",
        "1",
        "2",
      ]);
      expect(activeFlags()).toEqual(["false", "false", "false"]);
      // The highlighted turn still reads as its full message.
      expect(screen.getAllByTestId("session-turn")[0]).toHaveTextContent(
        "Where is my refund?",
      );
      // Typing alone never moves the stream.
      expect(scrolled).toHaveLength(0);
    });

    it("steps through matches with next/prev, wrapping, and scrolls to each", () => {
      renderConversation();
      searchFor("refund");
      const next = screen.getByRole("button", { name: "Next match" });
      const prev = screen.getByRole("button", { name: "Previous match" });

      fireEvent.click(next);
      expect(countText()).toMatch(/^1 of 3$/);
      expect(activeFlags()).toEqual(["true", "false", "false"]);
      expect(scrolled.at(-1)).toBe(marks()[0]);

      fireEvent.click(next);
      fireEvent.click(next);
      expect(countText()).toMatch(/^3 of 3$/);
      expect(activeFlags()).toEqual(["false", "false", "true"]);
      expect(scrolled.at(-1)).toBe(marks()[2]);

      fireEvent.click(next);
      expect(countText()).toMatch(/^1 of 3$/);
      expect(scrolled.at(-1)).toBe(marks()[0]);

      fireEvent.click(prev);
      expect(countText()).toMatch(/^3 of 3$/);
      expect(activeFlags()).toEqual(["false", "false", "true"]);
      expect(scrolled.at(-1)).toBe(marks()[2]);
      expect(scrolled).toHaveLength(5);
      // Stepping through matches never selects a trace; only the timeline does.
      expect(
        screen.getAllByTestId("session-trace").map((el) => el.dataset.selected),
      ).toEqual(["false", "false", "false"]);
      expect(
        screen
          .getAllByTestId("session-timeline-bar")
          .map((el) => el.getAttribute("aria-pressed")),
      ).toEqual(["false", "false", "false"]);
    });

    it("starts from the last match when prev comes first", () => {
      renderConversation();
      searchFor("refund");
      fireEvent.click(screen.getByRole("button", { name: "Previous match" }));
      expect(countText()).toMatch(/^3 of 3$/);
      expect(scrolled.at(-1)).toBe(marks()[2]);
    });

    it("moves on Enter and back on Shift+Enter in the search field", () => {
      renderConversation();
      searchFor("refund");
      const input = screen.getByTestId("session-search-input");

      fireEvent.keyDown(input, { key: "Enter" });
      expect(countText()).toMatch(/^1 of 3$/);
      fireEvent.keyDown(input, { key: "Enter" });
      expect(countText()).toMatch(/^2 of 3$/);
      expect(scrolled.at(-1)).toBe(marks()[1]);
      fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
      expect(countText()).toMatch(/^1 of 3$/);
      expect(activeFlags()).toEqual(["true", "false", "false"]);
      expect(scrolled.at(-1)).toBe(marks()[0]);
      expect(
        screen.getAllByTestId("session-trace").map((el) => el.dataset.selected),
      ).toEqual(["false", "false", "false"]);
    });

    it("resets the current match when the query changes", () => {
      renderConversation();
      searchFor("refund");
      fireEvent.click(screen.getByRole("button", { name: "Next match" }));
      expect(countText()).toMatch(/^1 of 3$/);

      searchFor("anything");
      expect(countText()).toMatch(/^1 match$/);
      expect(activeFlags()).toEqual(["false"]);
    });

    it("says No matches, and clears marks and count with the query", () => {
      renderConversation();
      searchFor("zzz-not-here");
      expect(countText()).toMatch(/^No matches$/);
      expect(marks()).toHaveLength(0);

      searchFor("");
      expect(countText()).toBe("");
      expect(marks()).toHaveLength(0);
      // Markdown mode is back: the message is shown in full again.
      expect(screen.getByText("Where is my refund?")).toBeVisible();
    });

    it("applies the query once typing pauses, restarting the wait on each keystroke", () => {
      renderConversation();
      const input = screen.getByTestId("session-search-input");

      typeQuery("ref");
      // The field shows the text at once; the search has not run.
      expect(input).toHaveValue("ref");
      expect(countText()).toBe("");
      expect(marks()).toHaveLength(0);
      act(() => {
        vi.advanceTimersByTime(SEARCH_DEBOUNCE_MS - 1);
      });
      expect(countText()).toBe("");
      expect(marks()).toHaveLength(0);

      // Another keystroke restarts the wait.
      typeQuery("refund");
      act(() => {
        vi.advanceTimersByTime(SEARCH_DEBOUNCE_MS - 1);
      });
      expect(input).toHaveValue("refund");
      expect(countText()).toBe("");
      expect(marks()).toHaveLength(0);

      act(() => {
        vi.advanceTimersByTime(1);
      });
      expect(countText()).toMatch(/^3 matches$/);
      expect(marks().map((el) => el.textContent)).toEqual([
        "refund",
        "Refund",
        "refund",
      ]);
      expect(scrolled).toHaveLength(0);
    });

    it("applies a query still waiting on the debounce when Enter steps", () => {
      renderConversation();
      const input = screen.getByTestId("session-search-input");
      typeQuery("refund");
      expect(countText()).toBe("");

      fireEvent.keyDown(input, { key: "Enter" });
      expect(countText()).toMatch(/^1 of 3$/);
      expect(activeFlags()).toEqual(["true", "false", "false"]);
      expect(scrolled.at(-1)).toBe(marks()[0]);

      // The cancelled timer never fires and resets the current match.
      act(() => {
        vi.advanceTimersByTime(SEARCH_DEBOUNCE_MS * 2);
      });
      expect(countText()).toMatch(/^1 of 3$/);
      expect(activeFlags()).toEqual(["true", "false", "false"]);
    });

    it("starts from the last match when Shift+Enter applies a waiting query", () => {
      renderConversation();
      const input = screen.getByTestId("session-search-input");
      typeQuery("refund");
      fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
      expect(countText()).toMatch(/^3 of 3$/);
      expect(scrolled.at(-1)).toBe(marks()[2]);
    });

    it("clears marks and count at once when the field is emptied", () => {
      renderConversation();
      searchFor("refund");
      expect(marks()).toHaveLength(3);

      typeQuery("");
      // No wait: clearing is immediate.
      expect(countText()).toBe("");
      expect(marks()).toHaveLength(0);
    });
  });

  describe("search scope over loaded traces", () => {
    withSearchTimers();

    it("explains the scope and offers Load all traces only with a query and more pages", () => {
      const onLoadAll = vi.fn();
      const view = renderConversation({ hasNextPage: true, onLoadAll });
      expect(screen.queryByTestId("session-search-scope-notice")).toBeNull();

      searchFor("refund");
      const notice = screen.getByTestId("session-search-scope-notice");
      expect(notice).toHaveTextContent("Search covers 3 loaded traces.");
      const loadAll = within(notice).getByRole("button", {
        name: "Load all traces",
      });
      expect(loadAll).toHaveAttribute("data-testid", "session-load-all");
      fireEvent.click(loadAll);
      expect(onLoadAll).toHaveBeenCalledTimes(1);

      view.unmount();
      renderConversation({ hasNextPage: false });
      searchFor("refund");
      expect(screen.queryByTestId("session-search-scope-notice")).toBeNull();
      expect(
        screen.queryByRole("button", { name: "Load all traces" }),
      ).toBeNull();
    });

    it("keeps Load all traces from starting twice while pages load", () => {
      renderConversation({ hasNextPage: true, isFetchingNextPage: true });
      searchFor("refund");
      expect(
        screen.getByRole("button", { name: "Load all traces" }),
      ).toBeDisabled();
    });

    it("drops the button at the cap and keeps the sentence", () => {
      // Message-less, untimed rows keep this render light; the notice depends
      // on the query and the loaded count, not on matches.
      const capped = Array.from({ length: MAX_LOADED_TRACES }, (_, i) =>
        row(`cap-${i}`, "", "", null),
      );
      renderConversation({ traces: capped, hasNextPage: true });
      searchFor("refund");
      expect(screen.getByTestId("session-search-scope-notice")).toHaveTextContent(
        `Search covers ${MAX_LOADED_TRACES} loaded traces.`,
      );
      expect(
        screen.queryByRole("button", { name: "Load all traces" }),
      ).toBeNull();
    });
  });

  it("selects a trace from its timeline bar and scrolls the stream to it", () => {
    renderConversation();
    const bars = screen.getAllByTestId("session-timeline-bar");
    expect(bars.map((el) => el.getAttribute("data-trace-id"))).toEqual([
      T0,
      T1,
      T2,
    ]);
    expect(
      screen.getAllByTestId("session-trace").map((el) => el.dataset.selected),
    ).toEqual(["false", "false", "false"]);

    fireEvent.click(bars[1]);

    expect(
      screen.getAllByTestId("session-trace").map((el) => el.dataset.selected),
    ).toEqual(["false", "true", "false"]);
    expect(section(T1)).toHaveAttribute("aria-current", "true");
    expect(section(T0)).not.toHaveAttribute("aria-current", "true");
    expect(screen.getAllByTestId("session-timeline-bar")[1]).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    // Exactly the selected trace's section scrolls, to its top, smoothly.
    expect(scrolled).toHaveLength(1);
    expect(scrolled[0]).toBe(section(T1));
    expect(scrolledArgs).toEqual([{ block: "start", behavior: "smooth" }]);
    // Selecting a trace never opens it.
    expect(screen.queryByTestId("trace-detail-drawer")).toBeNull();
  });

  it("opens one trace detail drawer from a trace header and closes it", () => {
    renderConversation();
    // No drawer is mounted, open or closed, until a trace is opened.
    expect(traceDrawer.props).toHaveLength(0);

    fireEvent.click(
      within(section(T1)).getByRole("button", { name: "Open trace" }),
    );

    expect(screen.getByTestId("trace-detail-drawer")).toHaveAttribute(
      "data-trace-id",
      T1,
    );
    // Only the opened trace's drawer ever rendered: no per-trace drawers.
    expect(new Set(traceDrawer.props.map((p) => p.traceId))).toEqual(
      new Set([T1]),
    );
    const opened = traceDrawer.props.at(-1);
    expect(opened).toMatchObject({
      traceId: T1,
      open: true,
      projectId: "p-1",
      hasPrev: false,
      hasNext: false,
    });
    // Opening a trace does not select it.
    expect(section(T1).dataset.selected).toBe("false");

    act(() => {
      (opened?.onClose as () => void)();
    });
    // The trace id stays for the closing animation.
    expect(traceDrawer.props.at(-1)).toMatchObject({ traceId: T1, open: false });
    expect(screen.queryByTestId("trace-detail-drawer")).toBeNull();
  });

  it("switches the one drawer to another trace instead of mounting a second", () => {
    renderConversation();
    fireEvent.click(
      within(section(T1)).getByRole("button", { name: "Open trace" }),
    );
    // T1 is not closed first: per-trace drawers would now show two.
    fireEvent.click(
      within(section(T2)).getByRole("button", { name: "Open trace" }),
    );

    const open = screen.getAllByTestId("trace-detail-drawer");
    expect(open).toHaveLength(1);
    expect(open[0]).toHaveAttribute("data-trace-id", T2);
    expect(traceDrawer.props.at(-1)).toMatchObject({ traceId: T2, open: true });
  });

  it("resolves the drawer's project from the opened trace when none is passed", () => {
    traceDetail.store.results.set(T1, { trace: { project: "proj-x" } });
    renderConversation({ projectId: undefined });
    // Nothing is read for the drawer until a trace is opened.
    expect(
      traceDetail.hook.mock.calls.filter(([id]) => id === T1),
    ).toHaveLength(0);

    fireEvent.click(
      within(section(T1)).getByRole("button", { name: "Open trace" }),
    );

    expect(traceDetail.hook).toHaveBeenCalledWith(T1, { projectId: undefined });
    expect(traceDrawer.props.at(-1)).toMatchObject({
      traceId: T1,
      open: true,
      projectId: "proj-x",
    });
  });

  it("fetches a trace's tool calls only when its section is expanded", () => {
    traceDetail.store.results.set(T1, TOOL_DETAIL);
    renderConversation();
    const fetchedIds = () =>
      traceDetail.hook.mock.calls.map(([id]) => id).filter(Boolean);
    expect(fetchedIds()).toEqual([]);

    fireEvent.click(
      within(section(T1)).getByRole("button", { name: "Tool calls" }),
    );

    expect(traceDetail.hook).toHaveBeenCalledWith(T1, { projectId: "p-1" });
    expect(new Set(fetchedIds())).toEqual(new Set([T1]));
    expect(
      within(section(T1)).getByTestId("session-tool-calls-list"),
    ).toHaveTextContent("lookup_order");
  });

  describe("states", () => {
    it("shows the loader while the first page loads, with the stream mounted", () => {
      renderConversation({ traces: [], loading: true });
      expect(screen.getByTestId("session-conversation-loading")).toBeInTheDocument();
      expect(screen.getByTestId("session-conversation-stream")).toBeInTheDocument();
      expect(screen.queryByTestId("session-conversation-empty")).toBeNull();
    });

    it("shows the empty state for a session read without traces", () => {
      renderConversation({ traces: [], loaded: true });
      expect(screen.getByTestId("session-conversation-empty")).toHaveTextContent(
        "No traces in this session",
      );
      expect(screen.queryByTestId("session-timeline")).toBeNull();
    });

    it("renders nothing before the session is read, instead of calling it empty", () => {
      renderConversation({ traces: [], loaded: false, loading: false });
      const stream = screen.getByTestId("session-conversation-stream");
      expect(stream).toBeEmptyDOMElement();
      expect(screen.queryByTestId("session-conversation-empty")).toBeNull();
      expect(screen.queryByText("No traces in this session")).toBeNull();
      expect(screen.queryByTestId("session-conversation-loading")).toBeNull();
      expect(screen.queryByTestId("session-conversation-error")).toBeNull();
      expect(screen.queryByTestId("session-search-input")).toBeNull();
    });

    it("shows the error state with Retry when nothing loaded", () => {
      const onRetry = vi.fn();
      renderConversation({ traces: [], error: true, onRetry });
      const error = screen.getByTestId("session-conversation-error");
      fireEvent.click(within(error).getByRole("button", { name: /retry/i }));
      expect(onRetry).toHaveBeenCalledTimes(1);
      expect(screen.queryByTestId("session-conversation-empty")).toBeNull();
    });

    it("keeps loaded traces and offers Retry when a later page fails", () => {
      const onRetry = vi.fn();
      renderConversation({ error: true, onRetry });
      expect(screen.getAllByTestId("session-trace")).toHaveLength(3);
      expect(screen.getByText(/couldn.t load more traces/i)).toBeVisible();
      fireEvent.click(screen.getByRole("button", { name: /retry/i }));
      expect(onRetry).toHaveBeenCalledTimes(1);
      expect(screen.queryByTestId("session-conversation-error")).toBeNull();
    });

    it("shows the bottom loader while the next page loads", () => {
      renderConversation({ isFetchingNextPage: true });
      expect(
        screen.getByTestId("session-conversation-loading-more"),
      ).toBeInTheDocument();
      expect(screen.getAllByTestId("session-trace")).toHaveLength(3);
    });
  });
});

// SessionTimeline and SessionToolCalls have their own unit tests in
// SessionTimeline.test.tsx and SessionToolCalls.test.tsx.

// The loop and the cap live in TracesDrawer.handleLoadAll; this drives them
// through the real SessionConversation's "Load all traces" button.
describe("Load all traces from the session drawer", () => {
  const PAGE_SIZE = 10;
  const pageOf = (index: number) => ({
    data: {
      result: {
        response: Array.from({ length: PAGE_SIZE }, (_, i) => ({
          trace_id: `trace-${index * PAGE_SIZE + i}`,
          input: `question ${index * PAGE_SIZE + i}`,
          output: "",
          system_metrics: { start_time: null, total_latency_ms: 0 },
        })),
      },
    },
  });
  // fetchNextPage resolves the observer result: all pages so far.
  const observerResult = (pageCount: number, hasNextPage: boolean) => ({
    isError: false,
    hasNextPage,
    data: {
      pages: Array.from({ length: pageCount }, (_, p) => pageOf(p)),
      pageParams: Array.from({ length: pageCount }, (_, p) => p),
    },
  });

  // Real timers here: the search applies after its debounce, so the notice is
  // awaited rather than read at once.
  const startLoadAll = async () => {
    sessionQuery.rows = pageOf(0).data.result.response;
    sessionQuery.hasNext = true;
    withProviders(
      <TracesDrawer
        open
        onClose={vi.fn()}
        rowData={{ session_id: "session-1" }}
      />,
    );
    typeQuery("question");
    expect(
      await screen.findByTestId("session-search-scope-notice"),
    ).toHaveTextContent(`Search covers ${PAGE_SIZE} loaded traces.`);
    fireEvent.click(screen.getByRole("button", { name: "Load all traces" }));
  };

  const settled = async () => {
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Load all traces" }),
      ).not.toBeDisabled(),
    );
    await act(async () => {});
  };

  it("fetches the next page while more pages remain, joining any running fetch", async () => {
    // Pages 2 and 3 report more; page 4 is the last.
    sessionQuery.fetchNext.mockImplementation(async () => {
      const calls = sessionQuery.fetchNext.mock.calls.length;
      return observerResult(calls + 1, calls < 3);
    });

    await startLoadAll();
    await waitFor(() => expect(sessionQuery.fetchNext).toHaveBeenCalledTimes(3));
    await settled();

    expect(sessionQuery.fetchNext).toHaveBeenCalledTimes(3);
    for (const [options] of sessionQuery.fetchNext.mock.calls) {
      expect(options).toEqual({ cancelRefetch: false });
    }
  });

  it("stops at the cap even when the server reports more pages", async () => {
    expect(MAX_LOADED_TRACES).toBe(200);
    // The server keeps reporting more pages well past the cap. The bound only
    // keeps a broken cap from looping forever: it then fails as 40 calls.
    sessionQuery.fetchNext.mockImplementation(async () => {
      const calls = sessionQuery.fetchNext.mock.calls.length;
      return observerResult(calls + 1, calls < 40);
    });

    await startLoadAll();
    // The first page holds 10 rows; each call adds 10, so the 19th call
    // reaches MAX_LOADED_TRACES (10 + 19 * 10 = 200) and the loop stops.
    const expectedCalls = (MAX_LOADED_TRACES - PAGE_SIZE) / PAGE_SIZE;
    await waitFor(() =>
      expect(sessionQuery.fetchNext).toHaveBeenCalledTimes(expectedCalls),
    );
    await settled();

    expect(sessionQuery.fetchNext).toHaveBeenCalledTimes(expectedCalls);
    for (const [options] of sessionQuery.fetchNext.mock.calls) {
      expect(options).toEqual({ cancelRefetch: false });
    }
  });
});
