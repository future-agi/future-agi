import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { readHandoff } from "src/sections/projects/observeHandoff";
import { enqueueSnackbar } from "notistack";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: http.get, post: http.post },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
// The trace drawer says which topic its opener gave its header.
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", async () => {
  const { useContext } = await import("react");
  const { TraceTopicContext } = await import(
    "src/components/traceDetail/traceTopicContext"
  );
  const Drawer = () => {
    const topic = useContext(TraceTopicContext);
    return (
      <div role="dialog" aria-label="Trace">
        {topic ? `Topic: ${topic.name} at ${topic.href}` : "No topic"}
      </div>
    );
  };
  return { default: Drawer };
});
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureDenied: () => false,
}));
vi.mock("../../results/KeepAnswering", () => ({ default: () => null }));
// The session drawer says which topic it was handed, and where it stands.
vi.mock("../../../../TracesDrawer/TracesDrawer", () => ({
  /* eslint-disable react/prop-types -- a stand-in */
  default: ({ topic, projectId, rowData, walk, notice, onClose }) => (
    <div role="dialog" aria-label="Session">
      {topic ? `Topic: ${topic.name} at ${topic.href}` : "No topic"}
      {notice}
      <p>
        {`${rowData.session_id} of ${projectId}, ${walk.index + 1} of ${walk.total}`}
      </p>
      <button
        type="button"
        disabled={!walk.nextId}
        title={walk.nameAt(1)}
        onClick={() => walk.onOpen(walk.nextId)}
      >
        Next
      </button>
      <button type="button" onClick={onClose}>
        Close
      </button>
    </div>
  ),
  /* eslint-enable react/prop-types */
}));
// The timeline draws itself, and a test can press one of its squares.
const charts = vi.hoisted(() => ({ timeline: null }));
vi.mock("../viz", async (importOriginal) => {
  const viz = await importOriginal();
  const Timeline = viz.AskTimeline;
  return {
    ...viz,
    AskTimeline: (props) => {
      charts.timeline = props;
      return <Timeline {...props} />;
    },
  };
});
// Topics off, as on a deployment without it: no Track as topic to read.
vi.mock("src/sections/topics/topicsTabFlag", async (importOriginal) => ({
  ...(await importOriginal()),
  useTopicsTabEnabled: () => false,
}));

import AskRunView from "../AskRunView";

const CONFIG = "config-1";
const QUESTION = {
  configId: CONFIG,
  templateId: "template-1",
  question: "Did the assistant resolve the customer's issue?",
  answerType: "yes_no",
  labels: ["Yes", "No"],
};
const WHY_PAGE = "/dashboard/insights/project-1/topics/why/e1";
const HUB = {
  inHub: true,
  projectId: "project-1",
  hasReports: true,
  setProject: () => {},
};
const theme = createTheme({ palette: palette("light") });

const runOf = ({ origin, counts = { Yes: 600, No: 400 }, ...extra } = {}) => ({
  taskId: "task-1",
  status: "done",
  questions: [QUESTION],
  records: null,
  summary: {
    total: 1000,
    counts: { [CONFIG]: counts },
    unsure: {},
    groups: {},
    scope: { label: "Past 7D", filters: [], date_preset: "7D", origin },
  },
  unit: "sessions",
  tz: "UTC",
  window: ["2026-11-25T00:00:00Z", "2026-12-02T00:00:00Z"],
  total: 1000,
  answered: 1000,
  failed: 0,
  pending: 0,
  notRead: 0,
  sample: null,
  control: vi.fn(),
  refetch: vi.fn(),
  ...extra,
});
const SAMPLE = {
  is_sample: true,
  can_extend: false,
  population: 184230,
  population_is_lower_bound: false,
  requested: 1000,
  read: 1000,
  next_size: 0,
};
const ok = (result) => Promise.resolve({ data: { result } });

// The last place the router went to, with its state.
const placed = { current: null };

function Where() {
  const location = useLocation();
  placed.current = location;
  return (
    <output data-testid="where">{location.pathname + location.search}</output>
  );
}

function renderRun(run, at = "/", props = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <InsightsHubContext.Provider value={HUB}>
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={[at]}>
            <AskRunView
              projectId="project-1"
              run={run}
              unit={run.unit}
              {...props}
            />
            <Where />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </InsightsHubContext.Provider>,
  );
}

// The summary with a split, Topics' rate, History and the rows table.
function serve({ split, rate, runs = [] } = {}) {
  http.get.mockImplementation((url, { params = {} } = {}) => {
    if (url.includes("instant-eval/summary")) return ok({ split });
    if (url.includes("topics/rate")) return ok(rate);
    if (url.includes("instant-eval/runs")) return ok({ runs, has_more: false });
    return ok({ rows: [], total: 0, next_cursor: null, params });
  });
}

beforeEach(() => {
  http.get.mockReset();
  http.post.mockReset();
  globalThis.sessionStorage?.clear?.();
});

describe("a run seeded from a change explanation, in the hub", () => {
  const origin = {
    kind: "why",
    label: "The explanation",
    href: WHY_PAGE,
    split: { by: "prompt_version", value: "v-24", label: "Prompt v2.4" },
    problem: "Yes",
  };

  it("leads back to the explanation and splits its answers by version", async () => {
    serve({
      split: {
        by: "prompt_version",
        value: "v-24",
        available: true,
        with: { n: 400, answers: { [CONFIG]: { Yes: 100, No: 300 } } },
        without: { n: 600, answers: { [CONFIG]: { Yes: 90, No: 510 } } },
      },
    });
    renderRun(runOf({ origin, counts: { Yes: 190, No: 810 } }));
    // The way back is Ask's; the explanation is named for what it is.
    expect(screen.getByRole("link", { name: "Ask" })).toHaveAttribute(
      "href",
      expect.stringMatching(/\/ask/),
    );
    const from = screen.getByRole("link", {
      name: "Asked from: the explanation of a change",
    });
    expect(from).toHaveAttribute("href", WHY_PAGE);
    const card = await screen.findByRole("region", { name: "Split" });
    expect(
      within(card).getByRole("heading", { name: "Split by prompt version" }),
    ).toBeInTheDocument();
    expect(
      within(card).getByRole("group", {
        name: "Prompt v2.4 sessions: 25.0% Yes",
      }),
    ).toBeInTheDocument();
    expect(
      within(card).getByRole("group", { name: "Earlier versions: 15.0% Yes" }),
    ).toBeInTheDocument();
    // Each bar is as long as its number says, and Yes is as red here as on
    // the rest of the page.
    const fills = [...card.querySelectorAll("[aria-hidden] > div")];
    expect(fills.map((fill) => getComputedStyle(fill).width)).toEqual([
      "25%",
      "15%",
    ]);
    expect(fills[0]).toHaveStyle({
      backgroundColor: theme.palette.status.danger.solid,
    });
    // "Yes" is the problem answer here, and the newer version has more.
    expect(card.querySelector('[data-worse="newer"]')).not.toBeNull();
    // Its ⓘ names the days both sides were read, as the design does.
    expect(
      within(card).getByLabelText("About Split by prompt version"),
    ).toHaveAttribute(
      "title",
      expect.stringMatching(/, same days \(\w+ \d+ – \w+ \d+\) · 40% of /),
    );
    const asked = http.get.mock.calls.find(([url]) =>
      url.includes("instant-eval/summary"),
    );
    expect(JSON.parse(asked[1].params.split)).toEqual({
      by: "prompt_version",
      value: "v-24",
    });
  });

  it("hands the explanation its way back to this run (its Ask crumb)", async () => {
    serve({ split: { by: "prompt_version", available: false } });
    const here = "/dashboard/insights/project-1/ask?run=task-1";
    const label = "Why did error rate rise?";
    renderRun(runOf({ origin: { ...origin, label } }), here);
    fireEvent.click(screen.getByRole("link", { name: `Asked from: ${label}` }));
    expect(placed.current.pathname).toBe(WHY_PAGE);
    expect(placed.current.state).toEqual({ from: "ask", back: here });
  });

  it("draws no split the run can't make", async () => {
    serve({ split: { by: "prompt_version", available: false } });
    renderRun(runOf({ origin }));
    await waitFor(() =>
      expect(http.get.mock.calls.some(([url]) => url.includes("summary"))).toBe(
        true,
      ),
    );
    expect(screen.queryByRole("region", { name: "Split" })).toBeNull();
  });

  // A question typed under the explanation: its origin names no bad answer.
  it.each([
    ["has less of what went wrong", "Did the agent hallucinate?", 40, null],
    ["has more of it", "Did the agent hallucinate?", 200, "newer"],
    ["answers a neutral question", "Is this a repeat customer?", 40, null],
  ])(
    "marks the newer side worse by the question itself: it %s",
    async (_why, question, yes, worse) => {
      serve({
        split: {
          by: "prompt_version",
          value: "v-24",
          available: true,
          with: { n: 400, answers: { [CONFIG]: { Yes: yes, No: 400 - yes } } },
          without: { n: 600, answers: { [CONFIG]: { Yes: 150, No: 450 } } },
        },
      });
      renderRun(
        runOf({
          origin: { ...origin, problem: undefined },
          questions: [{ ...QUESTION, question }],
        }),
      );
      const card = await screen.findByRole("region", { name: "Split" });
      expect(
        card.querySelector("[data-worse]")?.getAttribute("data-worse") ?? null,
      ).toBe(worse);
    },
  );
});

describe("a question whose bad answer is Yes", () => {
  const swatch = (name) =>
    within(screen.getByRole("region", { name: "Timeline of answers" }))
      .getByRole("button", { name })
      .querySelector("[aria-hidden]");
  const questions = [
    {
      ...QUESTION,
      question:
        "Did the agent say the refund was done while the tool said pending?",
    },
  ];

  it("leads its estimate with Yes and draws it in the card's red", async () => {
    serve();
    renderRun(
      runOf({ questions, sample: SAMPLE, counts: { Yes: 350, No: 650 } }),
    );
    expect(screen.getByText(/^≈ 35% Yes/)).toBeInTheDocument();
    expect(screen.queryByText(/^≈ 65% No/)).toBeNull();
    expect(swatch(/^Yes/)).toHaveStyle({
      backgroundColor: theme.palette.status.danger.solid,
    });
    expect(swatch(/^No/)).toHaveStyle({
      backgroundColor: theme.palette.text.disabled,
    });
  });

  // The origin's "No" is about the question it was handed over with, the
  // run's first.
  it.each([
    [
      "asked beside the one handed over",
      { kind: "topic", check: "resolution", problem: "No" },
      [QUESTION],
    ],
    ["reworded from it", { kind: "topic", check: "resolution" }, []],
  ])("keeps it when %s", (_why, origin, handed) => {
    serve();
    const asked = {
      ...QUESTION,
      configId: "q2",
      question: "Did the agent hallucinate?",
    };
    const run = runOf({ origin, questions: [...handed, asked] });
    run.summary.counts.q2 = { Yes: 700, No: 300 };
    renderRun(run, "/", { initialQuestion: "q2" });
    expect(swatch(/^Yes/)).toHaveStyle({
      backgroundColor: theme.palette.status.danger.solid,
    });
    expect(swatch(/^No/)).toHaveStyle({
      backgroundColor: theme.palette.text.disabled,
    });
  });

  // Its evaluator, saved before, names no answer or the other one, and its
  // words don't give it: the run's origin does, with a second question too.
  it.each([undefined, "No"])(
    "is marked beside another question (saved with %s)",
    (saved) => {
      serve();
      const shows = {
        ...QUESTION,
        question: "Does this session show “Tool failed”?",
        ...(saved ? { problemAnswer: saved } : {}),
      };
      const other = {
        ...QUESTION,
        configId: "q2",
        question: "Is this a repeat customer?",
      };
      const run = runOf({
        origin: { kind: "topic", problem: "Yes" },
        questions: [shows, other],
      });
      run.summary.counts.q2 = { Yes: 700, No: 300 };
      renderRun(run);
      expect(swatch(/^Yes/)).toHaveStyle({
        backgroundColor: theme.palette.status.danger.solid,
      });
      expect(swatch(/^No/)).toHaveStyle({
        backgroundColor: theme.palette.text.disabled,
      });
    },
  );
});

describe("a sample of a resolution question, against Topics", () => {
  const origin = { kind: "ask", check: "resolution" };

  it("says it differs from Topics when the gap is past its margin", async () => {
    serve({ rate: { value: 0.712, n: 9000, margin95: 0.01, source: "live" } });
    renderRun(runOf({ origin, sample: SAMPLE }));
    const chip = await screen.findByText("Differs from Topics");
    fireEvent.mouseOver(chip);
    // It names Topics' measure, which a handover asked for counts towards,
    // so it is not read against Topics' Resolved share.
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "60.0% Yes vs Topics 71.2% resolved or handed over on request, give or take 3.0 points on a random 1,000.",
    );
    const asked = http.get.mock.calls.find(([url]) =>
      url.includes("topics/rate"),
    );
    expect(asked[1].params).toMatchObject({
      // A handover the user asked for counts as resolved, as Ask's Yes does.
      measure: "ask_resolution",
      start: "2026-11-25T00:00:00Z",
      end: "2026-12-02T00:00:00Z",
    });
  });

  it("puts agreement in the numbers' ⓘ, not on the page", async () => {
    serve({ rate: { value: 0.61, n: 9000, margin95: 0.01, source: "live" } });
    renderRun(runOf({ origin, sample: SAMPLE }));
    await waitFor(() =>
      expect(
        http.get.mock.calls.some(([url]) => url.includes("topics/rate")),
      ).toBe(true),
    );
    fireEvent.mouseOver(await screen.findByLabelText("About these numbers"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Agrees with Topics: 60.0% Yes vs 61.0% resolved",
    );
    expect(screen.queryByText("Differs from Topics")).toBeNull();
  });

  it("asks nothing of Topics for the rows in view", () => {
    serve();
    renderRun(runOf({ origin }));
    expect(
      http.get.mock.calls.some(([url]) => url.includes("topics/rate")),
    ).toBe(false);
  });
});

describe("a session opened from its answer, in the hub", () => {
  it("shows the topic Topics put it in, leading to it", async () => {
    http.get.mockImplementation((url) =>
      url.includes("instant-eval/rows")
        ? ok({
            rows: [
              {
                id: "s1",
                time: "2026-11-30T10:00:00Z",
                excerpt: "Where is my refund?",
                user_id: "user-1",
                answers: {
                  [CONFIG]: { answer: "No", confidence: 0.9, status: "done" },
                },
              },
            ],
            total: 1,
            next_cursor: null,
          })
        : ok({}),
    );
    http.post.mockImplementation((url, body) =>
      url.includes("assignments/lookup")
        ? ok({
            topics: {
              [body.unit_ids[0]]: [
                { lens: "want", topic_id: "t-1", name: "Refund status" },
              ],
            },
          })
        : ok({}),
    );
    renderRun(runOf());
    fireEvent.click(await screen.findByText("Where is my refund?"));
    const drawer = await screen.findByRole("dialog", { name: "Session" });
    await waitFor(() =>
      expect(drawer).toHaveTextContent(
        "Topic: Refund status at /dashboard/insights/project-1/topics/want/t-1",
      ),
    );
    expect(http.post).toHaveBeenCalledWith(
      expect.stringContaining("assignments/lookup"),
      { project_id: "project-1", unit_ids: ["s1"], lenses: ["want"] },
      expect.anything(),
    );
  });

  it("goes on through the answer's rows, in their order", async () => {
    const rowOf = (id, excerpt) => ({
      id,
      time: "2026-11-30T10:00:00Z",
      excerpt,
      answers: { [CONFIG]: { answer: "No", confidence: 0.9, status: "done" } },
    });
    http.get.mockImplementation((url) =>
      url.includes("instant-eval/rows")
        ? ok({
            rows: [
              rowOf("s1", "Where is my refund?"),
              rowOf("s2", "Cancel my plan"),
            ],
            total: 2,
            next_cursor: null,
          })
        : ok({}),
    );
    http.post.mockImplementation(() => ok({}));
    renderRun(runOf());
    fireEvent.click(await screen.findByText("Where is my refund?"));
    const drawer = await screen.findByRole("dialog", { name: "Session" });
    expect(drawer).toHaveTextContent("s1 of project-1, 1 of 2");
    const next = screen.getByRole("button", { name: "Next" });
    expect(next).toHaveAttribute("title", "Cancel my plan");
    fireEvent.click(next);
    await waitFor(() =>
      expect(drawer).toHaveTextContent("s2 of project-1, 2 of 2"),
    );
    expect(next).toBeDisabled();
  });

  it("goes on past the rows that are loaded, and gives the focus back", async () => {
    const rowOf = (n) => ({
      id: `s${n}`,
      time: "2026-11-30T10:00:00Z",
      excerpt: `Question ${n}`,
      answers: { [CONFIG]: { answer: "No", confidence: 0.9, status: "done" } },
    });
    const all = Array.from({ length: 8 }, (_, k) => rowOf(k + 1));
    const cursors = [];
    http.get.mockImplementation((url, { params = {} } = {}) => {
      if (!url.includes("instant-eval/rows")) return ok({});
      cursors.push(params.cursor);
      const from = params.cursor ? 5 : 0;
      return ok({
        rows: all.slice(from, from + 5),
        total: 8,
        next_cursor: from ? null : "after-5",
      });
    });
    http.post.mockImplementation(() => ok({}));
    renderRun(runOf());
    const row = (await screen.findByText("Question 1")).closest("tr");
    row.focus();
    fireEvent.keyDown(row, { key: "Enter" });
    const drawer = await screen.findByRole("dialog", { name: "Session" });
    const next = screen.getByRole("button", { name: "Next" });
    expect(drawer).toHaveTextContent("s1 of project-1, 1 of 8");
    // Far from the last row that is here no more are read.
    expect(cursors).toEqual([undefined]);
    for (let n = 2; n <= 8; n += 1) {
      fireEvent.click(next);
      // eslint-disable-next-line no-await-in-loop
      await waitFor(() =>
        expect(drawer).toHaveTextContent(`s${n} of project-1, ${n} of 8`),
      );
    }
    expect(cursors).toEqual([undefined, "after-5"]);
    expect(next).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog", { name: "Session" })).toBeNull();
    expect(row).toHaveFocus();
  });
});

describe("a session past the rows the table has read", () => {
  const REFUND =
    "Did the agent say the refund was done while the tool said pending?";
  const recordOf = (n) => ({
    id: `s${n}`,
    unit: "sessions",
    // Newest first, as both the squares and the table are read.
    time: new Date(Date.UTC(2026, 10, 30, 10, 60 - n)).toISOString(),
    excerpt: `Question ${n}`,
    facets: {},
    answers: {
      [CONFIG]: {
        answer: n % 2 ? "Yes" : "No",
        confidence: 0.9,
        explanation: `Reason ${n}.`,
        status: "completed",
      },
    },
  });

  it("is walked in the squares' order, and says what was asked of it", async () => {
    // The table has the first two rows of six.
    http.get.mockImplementation((url) =>
      url.includes("instant-eval/rows")
        ? ok({
            rows: [recordOf(1), recordOf(2)],
            total: 6,
            next_cursor: "after-2",
          })
        : ok({}),
    );
    http.post.mockImplementation(() => ok({}));
    renderRun(
      runOf({
        questions: [{ ...QUESTION, question: REFUND }],
        records: [1, 2, 3, 4, 5, 6].map(recordOf),
        counts: { Yes: 3, No: 3 },
        window: ["2026-11-30T09:00:00Z", "2026-11-30T12:00:00Z"],
        total: 6,
        answered: 6,
      }),
    );
    await screen.findByText("Question 1");
    // Opened from its square, as the timeline does.
    act(() => charts.timeline.onOpen("s4"));
    const drawer = await screen.findByRole("dialog", { name: "Session" });
    expect(drawer).toHaveTextContent("s4 of project-1, 4 of 6");
    expect(drawer).toHaveTextContent(`${REFUND}No · Reason 4.`);
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() =>
      expect(drawer).toHaveTextContent("s5 of project-1, 5 of 6"),
    );
    expect(drawer).toHaveTextContent(`${REFUND}Yes · Reason 5.`);
  });
});

describe("a trace opened from its answer, in the hub", () => {
  // An agent's runs are its traces, and Topics counts them: the trace drawer
  // shows the topic as the session drawer does.
  it("shows the topic Topics put it in, leading to it", async () => {
    http.get.mockImplementation((url) =>
      url.includes("instant-eval/rows")
        ? ok({
            rows: [
              {
                id: "t1",
                time: "2026-11-30T10:00:00Z",
                excerpt: "Fix the failing test",
                answers: {
                  [CONFIG]: { answer: "No", confidence: 0.9, status: "done" },
                },
              },
            ],
            total: 1,
            next_cursor: null,
          })
        : ok({}),
    );
    http.post.mockImplementation((url, body) =>
      url.includes("assignments/lookup")
        ? ok({
            topics: {
              [body.unit_ids[0]]: [
                { lens: "want", topic_id: "t-9", name: "Fix a test" },
              ],
            },
          })
        : ok({}),
    );
    renderRun(runOf({ unit: "traces" }));
    fireEvent.click(await screen.findByText("Fix the failing test"));
    const drawer = await screen.findByRole("dialog", { name: "Trace" });
    await waitFor(() =>
      expect(drawer).toHaveTextContent(
        "Topic: Fix a test at /dashboard/insights/project-1/topics/want/t-9",
      ),
    );
    expect(http.post).toHaveBeenCalledWith(
      expect.stringContaining("assignments/lookup"),
      { project_id: "project-1", unit_ids: ["t1"], lenses: ["want"] },
      expect.anything(),
    );
  });
});

describe("the run's ⋯ menu in the hub", () => {
  const openMenu = () =>
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));

  it("edits as a new question, opens the evaluator, exports, copies and deletes", async () => {
    serve();
    http.post.mockResolvedValue({ data: { status: true } });
    renderRun(runOf());
    openMenu();
    [
      "Edit as a new question",
      "Open the evaluator in Evals",
      "Export answers (CSV)",
      "Copy link to this run",
      "Delete",
    ].forEach((name) =>
      expect(screen.getByRole("menuitem", { name })).toBeInTheDocument(),
    );
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Edit as a new question" }),
    );
    const where = new URL(
      screen.getByTestId("where").textContent,
      "http://app.test",
    );
    expect(where.pathname).toBe("/dashboard/insights/project-1/ask");
    const seed = readHandoff(where.searchParams.get("seed"));
    expect(seed.questions[0]).toMatchObject({
      question: QUESTION.question,
      answerType: "yes_no",
    });
    expect(seed.dateOption).toBe("7D");

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: /^Delete/ }));
    const dialog = await screen.findByRole("dialog", {
      name: "Delete this run?",
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(http.post).toHaveBeenCalledWith(
        expect.stringContaining("mark_eval_tasks_deleted"),
        { eval_task_ids: ["task-1"] },
      ),
    );
  });

  it("keeps Delete off while the run is still answering", () => {
    serve();
    renderRun(runOf({ status: "running", pending: 10, answered: 990 }));
    openMenu();
    expect(screen.getByRole("menuitem", { name: /^Delete/ })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("asks a resolution question of the rows in view on a random 1,000", () => {
    serve();
    renderRun(runOf({ origin: { kind: "view", check: "resolution" } }));
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: /^Ask on 1,000/ }));
    const where = new URL(
      screen.getByTestId("where").textContent,
      "http://app.test",
    );
    const seed = readHandoff(where.searchParams.get("seed"));
    // Its way back names the run it came from. The toast that says what was
    // filled in now comes from the composer once it has counted the whole
    // population, so it can name it (askComposerHub covers it): it asks for
    // that toast here instead of giving one without the count.
    expect(seed).toMatchObject({
      check: "resolution",
      filters: [],
      sampleNotice: 1000,
      origin: { kind: "ask", label: "The run on 1,000 sessions" },
      // The answer this run marks goes with its question.
      questions: [{ question: QUESTION.question, problemAnswer: "No" }],
    });
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      expect.stringMatching(/^Same question, on a random 1,000/),
    );
  });

  it("opens the random 1,000 already asked", async () => {
    serve({
      runs: [
        {
          task_id: "task-1k",
          status: "completed",
          run_type: "historical",
          unit: "sessions",
          rows: 1000,
          is_sample: true,
          population: 184230,
          config_ids: [CONFIG],
          questions: [QUESTION.question],
          counts: {},
        },
      ],
    });
    renderRun(runOf({ origin: { kind: "view", check: "resolution" } }));
    await waitFor(() =>
      expect(
        http.get.mock.calls.some(([url]) => url.includes("instant-eval/runs")),
      ).toBe(true),
    );
    openMenu();
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /^See 1,000 run/ }),
    );
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/insights/project-1/ask?run=task-1k&unit=sessions",
    );
  });
});
