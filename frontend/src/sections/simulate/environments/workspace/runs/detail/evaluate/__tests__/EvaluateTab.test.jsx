import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const checkAsk = vi.fn();
const launchAsk = vi.fn();
const listed = vi.fn();
vi.mock("src/api/simulate-environments/runAsks", async (orig) => ({
  ...(await orig()),
  checkAsk: (...args) => checkAsk(...args),
  launchAsk: (...args) => launchAsk(...args),
  useRunAsks: () => listed(),
  useRunAsk: () => ({ data: null, error: null }),
}));
vi.mock("../useRunCallIndex", () => ({
  default: () => ({
    count: 3,
    complete: true,
    failedIds: ["c1"],
    passedIds: ["c2", "c3"],
  }),
}));
vi.mock("../TrialAnswersView", () => ({ default: () => null }));

const { default: EvaluateTab } = await import("../EvaluateTab");
const { runAsksKey } = await import("src/api/simulate-environments/runAsks");
const { unansweredOn } = await import("../askLaunch");

const CHECK = {
  requested: 3,
  answers: 3,
  credits_estimate: 0.33,
  priced_by_use: [],
  refusal: null,
  questions: [{ name: "Was the caller upset?", ready: 3, by_kind: {} }],
};
// The list's summaries, as the server shows them.
const summaryOf = (id, name, rest = {}) => ({
  id,
  status: "done",
  requested: 3,
  selection_kind: "runs",
  note: "",
  questions: [{ name, kinds: ["transcript"], configured_eval: null }],
  ...rest,
});
const STARTED = summaryOf("ask-started", "Was the caller upset?", {
  status: "running",
  created_at: "2026-12-07T10:00:00Z",
});
const EARLIER = summaryOf("ask-earlier", "Did the caller say goodbye?", {
  created_at: "2026-12-07T09:00:00Z",
});
// Another person's ask on the run, listed before the lost launch's own.
const THEIRS = summaryOf("ask-theirs", "Was the agent polite?", {
  created_at: "2026-12-07T10:00:00Z",
});
// The lost launch's own ask when it read the calls handed over from the table.
const STARTED_SELECTED = summaryOf(
  "ask-started-selected",
  "Was the caller upset?",
  {
    status: "running",
    requested: 2,
    selection_kind: "calls",
    note: "Selected trials",
    created_at: "2026-12-07T10:00:00Z",
  },
);
const HANDED = { callIds: ["c2", "c3"], seq: 1 };
const asksOf = (results) => ({
  data: { pages: [{ results }] },
  isLoading: false,
  error: null,
  hasNextPage: false,
  fetchNextPage: vi.fn(),
  isFetchingNextPage: false,
});

// Checks wait out a 500 ms debounce: give each wait room past it.
const SLOW = { timeout: 3000 };

const renderTab = (executionId, props = {}) => {
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const tab = () => (
    <QueryClientProvider client={client}>
      <EvaluateTab executionId={executionId} runLabel="Run 2" {...props} />
    </QueryClientProvider>
  );
  const utils = render(tab());
  return { ...utils, invalidate, rerenderTab: () => utils.rerender(tab()) };
};

beforeEach(() => {
  checkAsk.mockReset();
  launchAsk.mockReset();
  listed.mockReset();
  checkAsk.mockResolvedValue(CHECK);
  listed.mockReturnValue(asksOf([]));
});

describe("EvaluateTab", () => {
  it("hides New while a blank form is already open, and shows it while a result is open", async () => {
    const user = userEvent.setup();
    listed.mockReturnValueOnce({
      ...asksOf([]),
      data: undefined,
      isLoading: true,
    });
    const loading = renderTab("tab-run-new-loading");
    expect(screen.queryByRole("tab", { name: "Ask a question" })).toBeNull();
    loading.unmount();

    const { unmount } = renderTab("tab-run-new-empty");
    expect(
      screen.getByRole("tab", { name: "Ask a question" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "New" })).toBeNull();
    unmount();

    listed.mockReturnValue(asksOf([EARLIER]));
    renderTab("tab-run-new-saved");
    await user.click(screen.getByRole("button", { name: "New" }));
    expect(
      screen.getByRole("textbox", { name: "Question 1" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "New" })).toBeNull();
  });

  it("reads the run's results again when a launch gets no answer, and stops doubting once the started ask is listed", async () => {
    launchAsk.mockRejectedValueOnce({ message: "Network Error" });
    const user = userEvent.setup();
    const { invalidate, rerenderTab } = renderTab("tab-run-1");

    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    const evaluate = () => screen.getByRole("button", { name: /^Evaluate/ });
    await waitFor(() => expect(evaluate()).toBeEnabled(), SLOW);
    await user.click(evaluate());

    expect(await screen.findByTestId("ask-error", {}, SLOW)).toHaveTextContent(
      /may have started/,
    );
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: runAsksKey("tab-run-1"),
    });
    expect(unansweredOn("tab-run-1")).toBe(true);

    // The refetch lists the ask the lost launch started.
    listed.mockReturnValue(asksOf([STARTED]));
    act(() => rerenderTab());
    await waitFor(() => expect(unansweredOn("tab-run-1")).toBe(false));
  });

  it("opens the ask a lost launch started once it is listed, so a press can't start a second", async () => {
    launchAsk.mockRejectedValueOnce({ message: "Network Error" });
    listed.mockReturnValue(asksOf([EARLIER]));
    const user = userEvent.setup();
    const { rerenderTab } = renderTab("tab-run-2");

    await user.click(screen.getByRole("button", { name: "New" }));
    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    const evaluate = () => screen.getByRole("button", { name: /^Evaluate/ });
    await waitFor(() => expect(evaluate()).toBeEnabled(), SLOW);
    await user.click(evaluate());
    expect(await screen.findByTestId("ask-error", {}, SLOW)).toHaveTextContent(
      /may have started/,
    );

    // The refetch lists the started ask ahead of the earlier one.
    listed.mockReturnValue(asksOf([STARTED, EARLIER]));
    act(() => rerenderTab());

    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: /^Evaluate/ }),
      ).not.toBeInTheDocument(),
    );
    expect(screen.queryByText(/may have started/)).not.toBeInTheDocument();
    const [started, earlier] = within(
      screen.getByTestId("evaluate-results"),
    ).getAllByRole("button");
    expect(started).toHaveAttribute("aria-current", "true");
    expect(earlier).not.toHaveAttribute("aria-current");
    expect(launchAsk).toHaveBeenCalledTimes(1);
    expect(unansweredOn("tab-run-2")).toBe(false);
  });

  it("keeps the composer and the key when another request's ask is listed, so a press returns the lost launch's ask", async () => {
    launchAsk
      .mockRejectedValueOnce({ message: "Network Error" })
      .mockResolvedValueOnce({ id: "ask-started" });
    listed.mockReturnValue(asksOf([EARLIER]));
    const user = userEvent.setup();
    const { rerenderTab } = renderTab("tab-run-3");

    await user.click(screen.getByRole("button", { name: "New" }));
    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    const evaluate = () => screen.getByRole("button", { name: /^Evaluate/ });
    await waitFor(() => expect(evaluate()).toBeEnabled(), SLOW);
    await user.click(evaluate());
    expect(await screen.findByTestId("ask-error", {}, SLOW)).toHaveTextContent(
      /may have started/,
    );

    listed.mockReturnValue(asksOf([THEIRS, EARLIER]));
    act(() => rerenderTab());

    expect(screen.getByTestId("ask-error")).toHaveTextContent(
      /may have started/,
    );
    expect(unansweredOn("tab-run-3")).toBe(true);
    await waitFor(() => expect(evaluate()).toBeEnabled(), SLOW);
    await user.click(evaluate());

    expect(launchAsk).toHaveBeenCalledTimes(2);
    expect(launchAsk.mock.calls[1][2].launchKey).toBe(
      launchAsk.mock.calls[0][2].launchKey,
    );
  });

  // T12
  it("a lost launch on handed-over calls that settles lets the hand-off go", async () => {
    launchAsk.mockRejectedValueOnce({ message: "Network Error" });
    listed.mockReturnValue(asksOf([EARLIER]));
    const onAskCallsUsed = vi.fn();
    const user = userEvent.setup();
    const { rerenderTab } = renderTab("tab-run-4", {
      askFor: HANDED,
      onAskCallsUsed,
    });
    expect(
      screen.getByRole("combobox", { name: "Which trials" }),
    ).toHaveTextContent("Selected trials · 2");

    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    const evaluate = () => screen.getByRole("button", { name: /^Evaluate/ });
    await waitFor(() => expect(evaluate()).toBeEnabled(), SLOW);
    await user.click(evaluate());
    expect(await screen.findByTestId("ask-error", {}, SLOW)).toHaveTextContent(
      /may have started/,
    );
    expect(onAskCallsUsed).not.toHaveBeenCalled();

    // The refetch lists the started ask ahead of the earlier one.
    listed.mockReturnValue(asksOf([STARTED_SELECTED, EARLIER]));
    act(() => rerenderTab());

    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: /^Evaluate/ }),
      ).not.toBeInTheDocument(),
    );
    expect(onAskCallsUsed).toHaveBeenCalledTimes(1);
  });

  // T12b (guard: passes on the base). A launch lost on an earlier visit
  // settles when the tab comes back, and leaves a newer hand-off alone.
  it("a lost launch from an earlier visit doesn't let a new hand-off go", async () => {
    launchAsk.mockRejectedValueOnce({ message: "Network Error" });
    listed.mockReturnValue(asksOf([EARLIER]));
    const user = userEvent.setup();
    const first = renderTab("tab-run-5");
    await user.click(screen.getByRole("button", { name: "New" }));
    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    const evaluate = () => screen.getByRole("button", { name: /^Evaluate/ });
    await waitFor(() => expect(evaluate()).toBeEnabled(), SLOW);
    await user.click(evaluate());
    expect(await screen.findByTestId("ask-error", {}, SLOW)).toHaveTextContent(
      /may have started/,
    );
    first.unmount();

    // Back on the tab with newly ticked calls, and the started ask listed.
    listed.mockReturnValue(asksOf([STARTED, EARLIER]));
    const onAskCallsUsed = vi.fn();
    renderTab("tab-run-5", { askFor: HANDED, onAskCallsUsed });

    await waitFor(() => expect(unansweredOn("tab-run-5")).toBe(false));
    expect(onAskCallsUsed).not.toHaveBeenCalled();
  });
});
