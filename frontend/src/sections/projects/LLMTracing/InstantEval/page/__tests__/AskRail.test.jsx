import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({ allowed: true }),
}));

const history = vi.hoisted(() => ({ runs: [], error: null, live: [] }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../../useInstantEval", async (importOriginal) => ({
  ...(await importOriginal()),
  useInstantEvalHistory: () => ({
    runs: history.runs,
    isLoading: false,
    isError: Boolean(history.error),
    error: history.error,
    refetch: vi.fn(),
  }),
  // The hub's live questions (AskLiveGroup), as useLiveQuestions lists them:
  // none unless a test sets some, so the group hides.
  useLiveQuestions: () => ({
    tasks: history.live,
    hasMore: false,
    isError: false,
    isLoading: false,
    refetch: vi.fn(),
  }),
  // Each live card's answer count.
  useLiveTaskCount: () => ({ count: 312, sampled: false }),
  // Their answer splits: none here.
  useLiveSplits: () => ({}),
}));
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { setTopicsTabOverride } from "src/sections/topics/topicsTabFlag";
import { setWhyExplainerOverride } from "src/sections/topics/why/whyExplainerFlag";
import AskRail from "../AskRail";
import { NO_COLOR, YES_COLOR } from "../../results/answerColors";
import { historyRun } from "../../useInstantEval";

const theme = createTheme({ palette: palette("light") });
const item = (extra = {}) => ({
  taskId: "failed-task",
  name: "Instant eval · Resolved?",
  status: "failed",
  unit: "users",
  rows: 3,
  createdAt: "2026-10-27T00:00:00Z",
  answered: 0,
  pending: 0,
  items: [
    {
      configId: "q1",
      templateId: "evaluator-1",
      question: "Resolved?",
      labels: ["Yes", "No"],
      answerType: "yes_no",
    },
  ],
  counts: {},
  ...extra,
});
function renderRail(onRecreate = vi.fn(), props = {}, inHub = false, hub = {}) {
  const onOpen = vi.fn();
  // The hub's live group reads its tasks through a query client.
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <InsightsHubContext.Provider
            value={{ inHub, projectId: "p1", ...hub }}
          >
            <AskRail
              projectId="p1"
              configsById={{}}
              onToggle={vi.fn()}
              onNew={vi.fn()}
              onOpen={onOpen}
              onRecreate={onRecreate}
              {...props}
            />
          </InsightsHubContext.Provider>
        </ThemeProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return onOpen;
}
beforeEach(() => {
  history.runs = [];
  history.error = null;
  history.live = [];
});

describe("history recovery", () => {
  it.each([
    [true, "Questions"],
    [false, "Instant eval"],
  ])("uses the correct history title in the hub (%s)", (inHub, title) => {
    renderRail(vi.fn(), {}, inHub);
    expect(screen.getByRole("heading", { name: title })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "New question" })).toBeEnabled();
  });

  it("names a failure before any answers and links directly to fixing the evaluator", () => {
    history.runs = [
      historyRun(
        {
          task_id: "failed-task",
          status: "failed",
          unit: "users",
          rows: 3,
          answered: 3,
          config_ids: ["q1"],
          questions: ["Resolved?"],
          counts: { q1: { __error__: 3 } },
        },
        { q1: item().items[0] },
      ),
    ];
    const onOpen = renderRail();
    const card = screen.getByRole("link", { name: "Open the run: Resolved?" });
    expect(
      within(card).getByText("Failed before answering"),
    ).toBeInTheDocument();
    expect(
      within(card).getByText(
        "No answers were saved. Check the evaluator or recreate the question.",
      ),
    ).toBeInTheDocument();
    const fix = within(card).getByRole("link", { name: "Fix evaluator" });
    expect(fix).toHaveAttribute("href", "/dashboard/evaluations/evaluator-1");
    fireEvent.keyDown(fix, { key: "Enter" });
    fireEvent.click(fix);
    expect(onOpen).not.toHaveBeenCalled();
  });

  it("offers question recreation instead of retrying a deleted evaluator", () => {
    const run = item();
    delete run.items[0].templateId;
    history.runs = [run];
    const onRecreate = vi.fn();
    const onOpen = renderRail(onRecreate);
    fireEvent.click(screen.getByRole("button", { name: "Recreate question" }));
    expect(onRecreate).toHaveBeenCalledExactlyOnceWith(run);
    expect(onOpen).not.toHaveBeenCalled();
  });

  it("keeps saved answers from a partially failed multi-question run", () => {
    history.runs = [
      item({
        answered: 0,
        items: [...item().items, { ...item().items[0], configId: "q2" }],
        counts: { q1: { Yes: 3 }, q2: { __error__: 3 } },
      }),
    ];
    renderRail();
    expect(screen.getByText("Failed · 3 answers saved")).toBeInTheDocument();
    expect(screen.queryByText("Failed before answering")).toBeNull();
  });

  it("uses answer counts instead of a certainty-looking percentage", () => {
    history.runs = [
      item({ status: "completed", answered: 3, counts: { q1: { Yes: 3 } } }),
    ];
    renderRail();
    expect(screen.getByText("3 Yes")).toBeInTheDocument();
    expect(screen.queryByText("Yes 100%")).toBeNull();
  });
});

describe("the open run's card while it is answered", () => {
  it("counts from the page's summary, not from History's own poll", () => {
    // History last polled at 8 rows; the page's summary says 2.
    history.runs = [
      item({
        taskId: "live-task",
        status: "running",
        unit: "sessions",
        rows: 49,
        answered: 8,
        pending: 41,
        counts: { q1: { Yes: 6, No: 2 } },
      }),
    ];
    renderRail(vi.fn(), {
      selectedId: "live-task",
      openProgress: {
        taskId: "live-task",
        settled: 2,
        total: 49,
        counts: { q1: { Yes: 3, No: 1 } },
      },
    });
    const card = screen.getByRole("link", { name: "Open the run: Resolved?" });
    expect(within(card).getByText(/2 of 49 answered/)).toBeInTheDocument();
    expect(within(card).getByText("3 Yes")).toBeInTheDocument();
    expect(within(card).queryByText(/8 of 49/)).toBeNull();
  });

  it("counts a run of several questions as its page does, not as answers", () => {
    // Run 9e0df0dd: its bar has question 1's 11 answers while 6 rows are
    // done with both questions.
    history.runs = [
      item({
        taskId: "live-task",
        status: "running",
        unit: "sessions",
        rows: 49,
        answered: 6,
        pending: 43,
        items: [...item().items, { ...item().items[0], configId: "q2" }],
        counts: { q1: { Yes: 1, No: 10 }, q2: { Yes: 7 } },
      }),
      item({
        taskId: "three-task",
        status: "running",
        unit: "sessions",
        rows: 49,
        answered: 4,
        pending: 45,
        items: [
          { ...item().items[0], question: "Three?" },
          { ...item().items[0], configId: "q2" },
          { ...item().items[0], configId: "q3" },
        ],
      }),
    ];
    renderRail(vi.fn(), {
      selectedId: "live-task",
      openProgress: {
        taskId: "live-task",
        settled: 6,
        total: 49,
        counts: { q1: { Yes: 1, No: 10 }, q2: { Yes: 7 } },
        status: "running",
      },
    });
    const card = screen.getByRole("link", { name: "Open the run: Resolved?" });
    expect(
      within(card).getByText(/6 of 49 done with both/),
    ).toBeInTheDocument();
    expect(within(card).queryByText(/6 of 49 answered/)).toBeNull();
    expect(within(card).getByText("10 No")).toBeInTheDocument();
    const three = screen.getByRole("link", { name: "Open the run: Three?" });
    expect(
      within(three).getByText(/4 of 49 done with all 3/),
    ).toBeInTheDocument();
  });

  // The bar fills with answers as they land; the rest stays grey.
  it("leaves the rows not answered yet as the bar's grey remainder", () => {
    history.runs = [
      item({
        taskId: "live-task",
        status: "running",
        unit: "sessions",
        rows: 46,
        answered: 5,
        pending: 41,
        counts: { q1: { Yes: 4, No: 1 } },
      }),
      item({
        taskId: "done-task",
        status: "completed",
        unit: "sessions",
        rows: 46,
        answered: 46,
        counts: { q1: { Yes: 40, No: 6 } },
      }),
    ];
    renderRail(vi.fn(), {}, true);
    const live = screen.getByRole("img", {
      name: "Answers: Yes 4 · No 1 · not answered yet 41",
    });
    expect(within(live).getByTestId("rail-pending")).toBeInTheDocument();
    const done = screen.getByRole("img", { name: "Answers: Yes 40 · No 6" });
    expect(within(done).queryByTestId("rail-pending")).toBeNull();
  });

  // A run quiet for a while, or interrupted, still has rows to come.
  it("keeps the grey remainder on a quiet or interrupted run", () => {
    history.runs = [
      item({
        taskId: "quiet-task",
        status: "running",
        unit: "sessions",
        rows: 500,
        answered: 400,
        pending: 100,
        lastActivityAt: new Date(Date.now() - 10 * 60_000).toISOString(),
        counts: { q1: { Yes: 300, No: 100 } },
      }),
      item({
        taskId: "stalled-task",
        status: "stalled",
        unit: "sessions",
        rows: 50,
        answered: 20,
        pending: 30,
        counts: { q1: { Yes: 15, No: 5 } },
      }),
    ];
    renderRail(vi.fn(), {}, true);
    const quiet = screen.getByRole("img", {
      name: "Answers: Yes 300 · No 100 · not answered yet 100",
    });
    expect(within(quiet).getByTestId("rail-pending")).toBeInTheDocument();
    const stalled = screen.getByRole("img", {
      name: "Answers: Yes 15 · No 5 · not answered yet 30",
    });
    expect(within(stalled).getByTestId("rail-pending")).toBeInTheDocument();
  });

  // Before the first answer lands the whole bar is the grey remainder, and
  // the count reads as every other count on the page ("1,000").
  it("draws an all-grey bar before a run's first answer", () => {
    history.runs = [
      item({
        taskId: "new-task",
        status: "running",
        unit: "sessions",
        rows: 1000,
        answered: 0,
        pending: 1000,
        counts: {},
      }),
      item({
        taskId: "done-empty",
        status: "completed",
        unit: "sessions",
        rows: 0,
        answered: 0,
        counts: {},
      }),
    ];
    renderRail(vi.fn(), {}, true);
    const bar = screen.getByRole("img", {
      name: "Answers: not answered yet 1000",
    });
    expect(within(bar).getByTestId("rail-pending")).toBeInTheDocument();
    expect(screen.getByText(/0 of 1,000 answered/)).toBeInTheDocument();
    // A finished run with no answers draws no bar.
    expect(screen.getAllByRole("img", { name: /^Answers: / })).toHaveLength(1);
  });

  it("keeps History's count for a run that isn't open", () => {
    history.runs = [
      item({
        taskId: "live-task",
        status: "running",
        unit: "sessions",
        rows: 49,
        answered: 8,
        pending: 41,
      }),
    ];
    renderRail(vi.fn(), {
      selectedId: "other-task",
      openProgress: { taskId: "other-task", settled: 2, total: 49 },
    });
    expect(screen.getByText(/8 of 49 answered/)).toBeInTheDocument();
  });
});

describe("the change template under the history", () => {
  beforeEach(() => {
    setTopicsTabOverride(true);
    setWhyExplainerOverride(true);
  });
  afterEach(() => {
    setTopicsTabOverride(null);
    setWhyExplainerOverride(null);
  });

  it("sits under its own heading in the hub, as the Reports rail writes it", () => {
    renderRail(vi.fn(), {}, true, { hasReports: true });
    expect(
      screen.getByRole("heading", { name: "Start from a template" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Why did a number change?" }),
    ).toBeInTheDocument();
  });

  it("shows no template outside the hub", () => {
    renderRail(vi.fn(), {}, false, { hasReports: true });
    expect(
      screen.queryByRole("heading", { name: "Start from a template" }),
    ).toBeNull();
    expect(
      screen.queryByRole("link", { name: "Why did a number change?" }),
    ).toBeNull();
  });
});

describe("the rail's cards inside the hub", () => {
  const done = (extra = {}) =>
    item({
      taskId: "done-task",
      status: "completed",
      unit: "sessions",
      rows: 1000,
      answered: 1000,
      createdAt: new Date().toISOString(),
      counts: { q1: { Yes: 708, No: 292 } },
      ...extra,
    });

  it("leads with a sample's size and age, and the count its red part stands for", () => {
    history.runs = [done({ isSample: true, population: 184230 })];
    renderRail(vi.fn(), {}, true);
    const card = screen.getByRole("link", { name: "Open the run: Resolved?" });
    const meta = within(card).getByText("Random 1,000 · just now");
    expect(meta).toHaveAttribute("title", "A random 1,000 of 184,230 sessions");
    expect(within(card).getByText("292 No")).toBeInTheDocument();
  });

  it.each([
    ["cancelled", "Stopped"],
    ["paused", "Paused"],
  ])("says how far a %s run got", (status, words) => {
    history.runs = [
      done({
        status,
        isSample: true,
        answered: 100,
        counts: { q1: { Yes: 42, No: 58 } },
      }),
    ];
    renderRail(vi.fn(), {}, true);
    const card = screen.getByRole("link", { name: "Open the run: Resolved?" });
    expect(within(card).getByText(words)).toBeInTheDocument();
    expect(
      within(card).getByText(/^Sessions · 100 of 1,000 answered/),
    ).toBeInTheDocument();
    // The rows never answered stay grey: the bar is not full.
    expect(within(card).getByTestId("rail-pending")).toHaveStyle({
      width: "90%",
    });
  });

  it("folds the runs that topics' evals started under one line, by their short names", () => {
    const evalRun = (taskId) =>
      done({
        taskId,
        items: [
          {
            ...item().items[0],
            name: "Avoided: Said it was done but the tool failed",
            question:
              "Did the agent avoid “Said it was done but the tool failed” in this session? It passes when: The session does not show it.",
          },
        ],
      });
    history.runs = [evalRun("e1"), done(), evalRun("e2")];
    renderRail(vi.fn(), {}, true);
    expect(screen.getAllByRole("link", { name: /^Open the run/ })).toHaveLength(
      1,
    );
    const fold = screen.getByRole("button", { name: "Topic evals · 2" });
    expect(fold).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(fold);
    const cards = screen.getAllByRole("link", {
      name: "Open the run: Avoided: Said it was done but the tool failed",
    });
    expect(cards).toHaveLength(2);
    // Yes is its good answer, whatever its topic's name says.
    expect(within(cards[0]).getByText("292 No")).toBeInTheDocument();
  });

  it("hints at a question only where its card cuts it", () => {
    history.runs = [done()];
    renderRail(vi.fn(), {}, true);
    const question = screen.getByText("Resolved?");
    fireEvent.mouseEnter(question);
    expect(question.title).toBe("");
    Object.defineProperty(question, "scrollHeight", { value: 60 });
    Object.defineProperty(question, "clientHeight", { value: 40 });
    fireEvent.mouseEnter(question);
    expect(question.title).toBe("Resolved?");
  });

  it("keeps a neutral question's own colours, and its Yes count", () => {
    history.runs = [
      done({
        items: [{ ...item().items[0], question: "Is it a repeat customer?" }],
      }),
    ];
    renderRail(vi.fn(), {}, true);
    const card = screen.getByRole("link", { name: /repeat customer/ });
    expect(within(card).getByText("708 Yes")).toBeInTheDocument();
    const [yes, no] = within(card).getByRole("img").children;
    expect(yes).toHaveStyle({ backgroundColor: YES_COLOR });
    expect(no).toHaveStyle({ backgroundColor: NO_COLOR });
  });

  it("marks the answer you want less of in red and the other grey, from the question's words", () => {
    const asked = (question) => [
      {
        configId: "q1",
        question,
        labels: ["Yes", "No"],
        answerType: "yes_no",
      },
    ];
    history.runs = [
      done(),
      done({
        taskId: "refund-task",
        items: asked(
          "Did the agent say the refund was done while the tool said pending?",
        ),
        counts: { q1: { Yes: 171, No: 248 } },
      }),
    ];
    renderRail(vi.fn(), {}, true);
    const bar = (name) =>
      within(screen.getByRole("link", { name })).getByRole("img", {
        name: /^Answers:/,
      }).children;
    const danger = { backgroundColor: theme.palette.status.danger.solid };
    const grey = { backgroundColor: theme.palette.text.disabled };
    // "Resolved?": No is the bad answer.
    const [yes, no] = bar("Open the run: Resolved?");
    expect(no).toHaveStyle(danger);
    expect(yes).toHaveStyle(grey);
    // A question about what went wrong: Yes is.
    const [claimed, matched] = bar(/^Open the run: Did the agent say/);
    expect(claimed).toHaveStyle(danger);
    expect(matched).toHaveStyle(grey);
  });

  // The answer a topic's hand-over names is saved with its question, and "Did
  // the user get “…” done?" says it itself.
  it.each([
    ["Did the user get “Cancel subscription” done?", undefined, "24 No", "No"],
    ["Does this session show “Tool failed”?", "Yes", "25 Yes", "Yes"],
  ])(
    "marks the bad answer of a topic's question: %s",
    (question, named, count, bad) => {
      history.runs = [
        done({
          items: [
            {
              configId: "q1",
              question,
              labels: ["Yes", "No"],
              answerType: "yes_no",
              ...(named ? { problemAnswer: named } : {}),
            },
          ],
          counts: { q1: { Yes: 25, No: 24 } },
        }),
      ];
      renderRail(vi.fn(), {}, true);
      expect(screen.getByText(count)).toBeInTheDocument();
      const [yes, no] = screen.getByRole("img", { name: /^Answers:/ }).children;
      expect(bad === "Yes" ? yes : no).toHaveStyle({
        backgroundColor: theme.palette.status.danger.solid,
      });
      expect(bad === "Yes" ? no : yes).toHaveStyle({
        backgroundColor: theme.palette.text.disabled,
      });
    },
  );

  // Its evaluator, saved before, names no answer or the other one: the run's
  // origin does, and the page passes it on.
  it.each([undefined, "Yes"])(
    "marks the open run's bad answer as its page does (saved with %s)",
    (named) => {
      const [asked] = item().items;
      history.runs = [
        done({
          items: [
            {
              ...asked,
              question: "Is it a repeat customer?",
              ...(named ? { problemAnswer: named } : {}),
            },
          ],
        }),
      ];
      const openProgress = {
        taskId: "done-task",
        settled: 1000,
        total: 1000,
        counts: { q1: { Yes: 708, No: 292 } },
        status: "done",
        problem: "No",
      };
      renderRail(vi.fn(), { selectedId: "done-task", openProgress }, true);
      expect(screen.getByText("292 No")).toBeInTheDocument();
      const [yes, no] = screen.getByRole("img", { name: /^Answers:/ }).children;
      expect(no).toHaveStyle({
        backgroundColor: theme.palette.status.danger.solid,
      });
      expect(yes).toHaveStyle({
        backgroundColor: theme.palette.text.disabled,
      });
    },
  );

  // The origin names its answer for the run's first question only.
  it("marks the origin's bad answer on the first question's card alone", () => {
    const [asked] = item().items;
    const [first, second] = ["Is it a repeat customer?", "Is it a trial?"];
    history.runs = [
      done({
        items: [
          { ...asked, question: first },
          { ...asked, configId: "q2", question: second },
        ],
      }),
    ];
    const counts = { Yes: 708, No: 292 };
    const openProgress = {
      taskId: "done-task",
      settled: 1000,
      total: 1000,
      counts: { q1: counts, q2: counts },
      status: "done",
      problem: "Yes",
    };
    renderRail(vi.fn(), { selectedId: "done-task", openProgress }, true);
    const yes = (question) =>
      within(
        screen.getByRole("link", { name: `Open the run: ${question}` }),
      ).getByRole("img", { name: /^Answers:/ }).children[0];
    const red = { backgroundColor: theme.palette.status.danger.solid };
    expect(yes(first)).toHaveStyle(red);
    expect(yes(second)).not.toHaveStyle(red);
  });

  it("counts a whole view's rows by their noun", () => {
    history.runs = [done({ rows: 49, counts: { q1: { Yes: 25, No: 24 } } })];
    renderRail(vi.fn(), {}, true);
    expect(screen.getByText("49 sessions · just now")).toBeInTheDocument();
  });

  it("gives a category question's top answer as its share", () => {
    history.runs = [
      done({
        items: [
          {
            configId: "q1",
            question: "Why did they get in touch?",
            answerType: "category",
            labels: ["Refunds", "Orders"],
          },
        ],
        counts: { q1: { Refunds: 60, Orders: 40 } },
      }),
    ];
    renderRail(vi.fn(), {}, true);
    expect(screen.getByText("Refunds 60%")).toBeInTheDocument();
  });

  it("gives each question asked in one pass its own card", () => {
    const run = done({
      items: [
        item().items[0],
        { ...item().items[0], configId: "q2", question: "Polite?" },
      ],
      counts: { q1: { Yes: 3 }, q2: { No: 2 } },
    });
    history.runs = [run];
    const onOpen = renderRail(
      vi.fn(),
      { selectedId: "done-task", selectedQuestion: "q2" },
      true,
    );
    const first = screen.getByRole("link", { name: "Open the run: Resolved?" });
    const second = screen.getByRole("link", { name: "Open the run: Polite?" });
    expect(screen.queryByText(/more question/)).toBeNull();
    expect(second).toHaveAttribute("aria-current", "page");
    expect(first).not.toHaveAttribute("aria-current");
    fireEvent.click(second);
    expect(onOpen).toHaveBeenCalledWith(run, "q2");
    fireEvent.click(first);
    expect(onOpen).toHaveBeenLastCalledWith(run, undefined);
  });

  // A question answered live, as useLiveQuestions lists it.
  const HANDOVER = "Did the agent hand over when asked?";
  const liveTask = (taskId, question) => ({
    taskId,
    question,
    status: "running",
    unit: "traces",
    questions: 1,
    createdAt: "2026-12-01T17:14:00Z",
  });

  it("lists the questions answered live under Always on, after Today and before older runs", () => {
    // Today's run, then one from October ("Older").
    history.runs = [
      done(),
      item({ taskId: "old-task", status: "completed", answered: 3 }),
    ];
    history.live = [liveTask("live-task", HANDOVER)];
    renderRail(vi.fn(), {}, true);
    const headings = screen.getAllByRole("heading", { level: 2 });
    const names = headings.map((heading) => heading.textContent);
    expect(names.indexOf("Today")).toBeGreaterThan(-1);
    expect(names.indexOf("Always on")).toBe(names.indexOf("Today") + 1);
    expect(names.indexOf("Older")).toBe(names.indexOf("Always on") + 1);
    const group = screen.getByRole("region", { name: "Always on" });
    const card = within(group).getByRole("link", {
      name: `Open the live question: ${HANDOVER}`,
    });
    expect(within(card).getByText("Live · 312 answered")).toBeInTheDocument();
  });

  it("narrows the questions answered live with the rail's search", async () => {
    history.runs = [done()];
    history.live = [
      liveTask("live-task", HANDOVER),
      liveTask("polite-task", "Was the agent polite?"),
    ];
    renderRail(vi.fn(), {}, true);
    const group = screen.getByRole("region", { name: "Always on" });
    expect(within(group).getAllByRole("link")).toHaveLength(2);
    fireEvent.change(
      screen.getByRole("textbox", { name: "Search past questions" }),
      { target: { value: "hand over" } },
    );
    await waitFor(() =>
      expect(within(group).getAllByRole("link")).toHaveLength(1),
    );
    expect(
      within(group).getByRole("link", {
        name: `Open the live question: ${HANDOVER}`,
      }),
    ).toBeInTheDocument();
  });

  // The design's words: no question matches, and the button clears the
  // search (there is no filter to clear).
  it("says no question matches a search, and clears the search", async () => {
    // The server finds nothing for the search.
    history.runs = [];
    renderRail(vi.fn(), {}, true);
    const box = screen.getByRole("textbox", { name: "Search past questions" });
    fireEvent.change(box, { target: { value: "zzqx" } });
    expect(
      await screen.findByText("No questions match “zzqx”"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Clear filters" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Clear search" }));
    expect(box).toHaveValue("");
  });

  it("names its toggle by the rail's title in the hub", () => {
    history.runs = [done()];
    renderRail(vi.fn(), {}, true);
    expect(
      screen.getByRole("button", { name: "Hide questions" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Hide past questions" }),
    ).toBeNull();
  });

  it("shows no Always on group without live questions", () => {
    history.runs = [done()];
    renderRail(vi.fn(), {}, true);
    expect(screen.queryByText("Always on")).toBeNull();
  });

  it("shows no Always on group outside the hub or in the empty preview", () => {
    history.runs = [done()];
    history.live = [liveTask("live-task", HANDOVER)];
    renderRail();
    renderRail(vi.fn(), { empty: true }, true);
    expect(screen.queryByText("Always on")).toBeNull();
  });

  it("fills its New question button beside an open run", () => {
    renderRail(vi.fn(), { selectedId: "task-1" }, true);
    expect(screen.getByRole("button", { name: "New question" })).toHaveClass(
      "MuiButton-contained",
    );
  });

  it("leaves the one filled button to the composer beside it", () => {
    renderRail(vi.fn(), { selectedId: null }, true);
    expect(screen.getByRole("button", { name: "New question" })).toHaveClass(
      "MuiButton-outlined",
    );
  });

  it("keeps one card per run with its count on Observe", () => {
    history.runs = [
      done({
        isSample: true,
        population: 184230,
        items: [
          item().items[0],
          { ...item().items[0], configId: "q2", question: "Polite?" },
        ],
      }),
    ];
    renderRail();
    expect(screen.getByText("+1 more question")).toBeInTheDocument();
    expect(screen.queryByText(/^Random 1,000/)).toBeNull();
    expect(screen.getByRole("button", { name: "New question" })).toHaveClass(
      "MuiButton-outlined",
    );
  });
});

describe("History that can't be read", () => {
  it("offers no retry for a project that is gone", () => {
    history.error = { statusCode: 404, result: "Project not found" };
    renderRail();
    expect(screen.getByText("No past questions to show.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("offers a retry for a read that failed on the way", () => {
    history.error = { statusCode: 503 };
    renderRail();
    expect(
      screen.getByText(/Past questions couldn't be loaded/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });
});

describe("where a run that isn't done stands", () => {
  const ago = (ms) => new Date(Date.now() - ms).toISOString();
  const liveRun = (taskId, question, lastActivityAt) =>
    item({
      taskId,
      status: "running",
      unit: "sessions",
      rows: 49,
      answered: 8,
      pending: 41,
      lastActivityAt,
      items: [{ ...item().items[0], configId: taskId, question }],
    });
  const card = (question) =>
    screen.getByRole("link", { name: `Open the run: ${question}` });

  afterEach(() => vi.useRealTimers());

  it("takes the open run's state from its page", () => {
    // History still says running; the page knows its workflow is gone.
    history.runs = [liveRun("open-task", "Resolved?", ago(5_000))];
    renderRail(vi.fn(), {
      selectedId: "open-task",
      openProgress: {
        taskId: "open-task",
        settled: 8,
        total: 49,
        counts: {},
        status: "stalled",
      },
    });
    const open = card("Resolved?");
    // The state is a status badge; the line beside it says how far it got.
    expect(within(open).getByText("Interrupted")).toBeInTheDocument();
    expect(within(open).getByText(/8 of 49 answered/)).toBeInTheDocument();
    expect(
      within(open).getByTitle("Interrupted before finishing"),
    ).toBeInTheDocument();
    expect(within(open).queryByTitle("Still being answered")).toBeNull();
  });

  it("says another live run hasn't moved, from when it last did", () => {
    history.runs = [
      liveRun("quiet-task", "Quiet?", ago(5 * 60_000)),
      liveRun("busy-task", "Busy?", ago(10_000)),
    ];
    renderRail();
    const quiet = card("Quiet?");
    expect(within(quiet).getByTitle("No progress lately")).toHaveTextContent(
      "No progress lately",
    );
    expect(within(quiet).getByText(/8 of 49 answered/)).toBeInTheDocument();
    const busy = card("Busy?");
    expect(within(busy).getByText(/8 of 49 answered/)).toBeInTheDocument();
    expect(within(busy).queryByText(/No progress lately/)).toBeNull();
    expect(within(busy).getByTitle("Still being answered")).toHaveTextContent(
      "Running",
    );
  });

  it("turns quiet as time passes, with no new poll", () => {
    vi.useFakeTimers();
    history.runs = [liveRun("busy-task", "Busy?", ago(80_000))];
    renderRail();
    expect(
      within(card("Busy?")).getByTitle("Still being answered"),
    ).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(15_000);
    });
    expect(
      within(card("Busy?")).getByTitle("No progress lately"),
    ).toBeInTheDocument();
  });
});
