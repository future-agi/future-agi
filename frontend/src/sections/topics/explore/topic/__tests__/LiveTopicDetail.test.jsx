import React from "react";
import {
  act,
  cleanup,
  configure,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  MemoryRouter,
  Outlet,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, alpha, createTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { roomAtEnd } from "src/sections/common/ux/__tests__/roomAtEnd";
import { readHandoff } from "src/sections/projects/observeHandoff";
import { createLiveCohorts } from "../../live/liveCohort";
import { liveTopicPath } from "../../live/liveModel";
import LiveTopicDetail from "../LiveTopicDetail";
import {
  captionRelease,
  chartPeriod,
  didTip,
  leadAlert,
  silentChipTip,
  silentTip,
  storyOrder,
} from "../topicPageModel";

const h = vi.hoisted(() => ({
  mode: "model",
  status: "live",
  lenses: undefined,
  whyOn: true,
  canRun: true,
  detail: vi.fn(),
  sessions: vi.fn(),
  examples: null,
  walk: vi.fn(),
  screen: vi.fn(),
  why: vi.fn(),
  plan: vi.fn(),
  units: vi.fn(),
  chart: vi.fn(),
  filter: vi.fn(),
  ask: vi.fn(),
  edit: vi.fn(),
  undo: vi.fn(),
  live: vi.fn(),
  alerts: vi.fn(),
  fold: vi.fn(),
  filterMounts: 0,
}));
vi.mock("../../api/configApi", () => ({
  useTopicsConfig: () => ({
    data: {
      reading_mode: h.mode,
      unit: "sessions",
      status: h.status,
      lenses: h.lenses,
    },
  }),
}));
vi.mock("../../../why/whyList", () => ({
  useWhyInTopics: () => ({ on: h.whyOn, projectId: "p1" }),
}));
// The project's model switches, read for a project only with explanations on.
vi.mock("../../../why/modelSwitches", () => ({
  useModelSwitches: (projectId) => (projectId ? h.switches : []),
}));
// The page's reads are stubbed; a picked "Which groups" card reads nothing
// here, and the error helpers stay real.
vi.mock("../../api/topicApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useTopicDetail: h.detail,
  fetchTopicUnits: h.units,
  useTopicConcentration: () => ({}),
}));
// The reads are stubbed; the error helpers stay real, as the edit messages
// read them.
vi.mock("../../api/topicSessionsApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useTopicSessions: (...args) => h.sessions(...args),
}));
// The list Prev and Next go through has its own tests.
vi.mock("../../../conversation/useConversationWalk", async (original) => ({
  ...(await original()),
  default: (...args) => h.walk(...args),
}));
// So does the screen a conversation is read in: here, what the page hands it,
// and what comes back when somebody presses what the page brought.
vi.mock("src/sections/projects/TracesDrawer/TracesDrawer", () => ({
  default: (props) => {
    h.screen(props);
    const { rowData, actions, removal, walk, onClose } = props;
    const go = (id) => (id ? walk.onOpen(id) : undefined);
    return (
      <div role="dialog" aria-label="Conversation" data-id={rowData.session_id}>
        {actions.map(({ id, text, tip, busy, onClick }) => (
          <button
            key={id}
            type="button"
            title={tip}
            disabled={busy}
            onClick={onClick}
          >
            {text}
          </button>
        ))}
        {removal && !removal.movedFrom && (
          <button type="button" onClick={() => removal.run(rowData.session_id)}>
            Remove
          </button>
        )}
        {removal?.movedFrom && <p>{`Moved out of ${removal.movedFrom}`}</p>}
        {removal?.onUndo && (
          <button type="button" onClick={removal.onUndo}>
            Undo
          </button>
        )}
        <button type="button" onClick={() => go(walk.nextId)}>
          Next
        </button>
        <button type="button" onClick={onClose}>
          Close
        </button>
      </div>
    );
  },
}));
// Every change is a POST to the edits endpoint; the messages stay real.
vi.mock("../../api/editsApi", async (importOriginal) => ({
  ...(await importOriginal()),
  postTopicEdit: (...args) => h.edit(...args),
  undoTopicEdit: (...args) => h.undo(...args),
}));
// The alert view's read of the topic's alerts, and the Track drawer's
// saves.
vi.mock("../../api/alertsApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useTopicAlerts: (...args) => h.alerts(...args),
  useSaveTopicAlert: () => ({ mutateAsync: vi.fn() }),
  useDeleteTopicAlert: () => ({ mutateAsync: vi.fn() }),
}));
// The merge picker's list of the lens's topics.
vi.mock("../../live/liveApi", () => ({
  useLiveRead: (...args) => h.live(...args),
}));
// The hand-off's seed, as Ask would receive it: recorded, then stashed and
// linked as the real link does, so readHandoff reads it back.
vi.mock("src/sections/projects/observeHandoff", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    askLink: (...args) => {
      h.ask(...args);
      return actual.askLink(...args);
    },
  };
});
vi.mock("../loop/LiveCloseLoop", () => ({
  default: (props) => {
    h.plan(props);
    return <section id="fix-plan" tabIndex={-1} aria-label="Close the loop" />;
  },
}));
// Three steps, as where Ask is denied and Create eval is left out.
vi.mock("../loop/useLoopSteps", () => ({
  useSimulateReady: () => true,
  useLoopSteps: () => ({ steps: ["eval", "dataset", "watch"] }),
}));
vi.mock("../CloseLoop", () => ({ CLOSE_LOOP_ID: "fix-plan" }));
// The Explore fold has its own tests; here, only what the page asks of it.
vi.mock("../TopicExploreFold", () => ({
  default: (props) => {
    h.fold(props);
    return <section aria-label="Explore this topic" />;
  },
}));
vi.mock("../../../why/TopicWhyButton", () => ({
  default: (props) => {
    h.why(props);
    return <button type="button">Explain this change</button>;
  },
}));
vi.mock("../../TopicDetailSummary", () => ({
  DetailChart: (props) => {
    h.chart(props);
    return <section aria-label="Resolution rate over time" />;
  },
}));
vi.mock("../../TopicsScope", async (importOriginal) => {
  const { useEffect } = await import("react");
  return {
    ...(await importOriginal()),
    ScopeFilter: (props) => {
      h.filter(props);
      useEffect(() => {
        h.filterMounts += 1;
      }, []);
      return null;
    },
  };
});
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { INSTANT_EVAL: "instant_eval" },
  useFeatureDenied: () => false,
}));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => h.canRun,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/traceDetailDrawer/addToDataset/add-dataset", () => ({
  default: ({ overlay, about, selectedTraces }) => (
    <output data-testid="dataset">
      {JSON.stringify({ overlay, about, selectedTraces })}
    </output>
  ),
}));
// The rest of notistack stays real: the breakdown's Split by loads lazily
// with the filter panel, whose imports reach the app's snackbar styles.
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));

const DAY = 86400000;
const range = {
  start: "2026-11-18T00:00:00.000Z",
  end: "2026-12-02T00:00:00.000Z",
};
const series = Array.from({ length: 14 }, (_, i) => ({
  date: new Date(Date.UTC(2026, 10, 18 + i)).toISOString().slice(0, 10),
  sessions: 900,
  measure: i < 7 ? 0.92 : 0.61,
}));
const metrics = [
  {
    id: "sessions",
    label: "Sessions",
    value: 12480,
    previous: 11774,
    delta: 0.06,
    significant: false,
    unit: "count",
    higher_is_better: true,
  },
  {
    id: "measure",
    label: "Resolution rate",
    value: 0.61,
    previous: 0.92,
    delta: -0.31,
    significant: true,
    unit: "pct",
    higher_is_better: true,
    why: { explanation_id: "e1", clickable: true },
  },
  {
    id: "users",
    label: "Users",
    value: 10395,
    previous: 9806,
    delta: 0.06,
    significant: false,
    unit: "count",
    higher_is_better: true,
  },
  {
    id: "escalated",
    label: "Escalated",
    value: 387,
    previous: 380,
    delta: 0.01,
    significant: false,
    unit: "count",
    delta_unit: "pct",
    higher_is_better: false,
    hint: "3% of this topic",
  },
  {
    id: "cost_per_session",
    label: "Cost per session",
    value: 0.049,
    previous: 0.042,
    delta: 0.17,
    significant: false,
    unit: "usd",
    higher_is_better: false,
  },
];
const panelRow = {
  field: "tenant",
  fieldType: "string",
  apiColType: "SPAN_ATTRIBUTE",
  operator: "equals",
  value: "private-filter",
};

function detail({ topic, ...rest } = {}) {
  return {
    topic: {
      id: "t1",
      lens: "want",
      name: "Refund status",
      sessions: 12480,
      chips: ["got_worse", "no_tool"],
      why: { explanation_id: "e1", clickable: true },
      ...topic,
    },
    lens: { id: "want", name: "What users want" },
    unit: "sessions",
    unit_label: { one: "session", many: "sessions" },
    metrics,
    series,
    markers: [
      {
        id: "m0",
        name: "Prompt v2.3",
        at: "2026-11-19T09:00:00+00:00",
        kind: "release",
        attributed: false,
      },
      {
        id: "m1",
        name: "Prompt v2.4",
        at: "2026-11-24T10:00:00+00:00",
        kind: "release",
        attributed: true,
        rule: "rate_gap",
      },
      {
        id: "m2",
        name: "Before the chart",
        at: "2026-10-01T10:00:00+00:00",
        kind: "release",
        attributed: true,
        rule: "rate_gap",
      },
    ],
    alert: null,
    subtopics: [],
    concentration: [],
    story: "default",
    ...rest,
  };
}

let goBy;
function Where() {
  const { pathname, search } = useLocation();
  goBy = useNavigate();
  return (
    <>
      <output data-testid="where">{search}</output>
      <output data-testid="path">{pathname}</output>
    </>
  );
}
const search = () =>
  new URLSearchParams(screen.getByTestId("where").textContent);
const pathname = () => screen.getByTestId("path").textContent;

function mount({
  store,
  cohort,
  start = range.start,
  end = range.end,
  goal,
  example,
  client,
  action,
  lens = "want",
  topicId = "t1",
  measure = lens === "short" ? "ended_badly" : "resolution_rate",
  state,
  turn,
  trace,
  only,
} = {}) {
  const liveCohorts = store ?? createLiveCohorts("p1", "ws");
  const preview = Object.entries({ state, turn, trace, only })
    .filter(([, value]) => value)
    .map(([key, value]) => `&${key}=${value}`)
    .join("");
  const path = liveTopicPath(
    {
      project_id: "p1",
      lens,
      measure,
      compare: "prev7",
      cohort,
      start,
      end,
    },
    { id: topicId, ...(goal != null ? { goal } : {}) },
    action,
    example,
  );
  const url = `${path}${preview}`;
  const page = (
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route element={<Outlet context={{ liveCohorts }} />}>
            <Route
              path="/dashboard/insights/:observeId/topics/:lens/:topicId"
              element={
                <>
                  <LiveTopicDetail />
                  <Where />
                </>
              }
            />
          </Route>
          {/* Anywhere the page sends someone (back to the Topics list). */}
          <Route path="*" element={<Where />} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>
  );
  // null: a page that can ask for nothing.
  render(
    client === null ? (
      page
    ) : (
      <QueryClientProvider client={client ?? new QueryClient()}>
        {page}
      </QueryClientProvider>
    ),
  );
  return liveCohorts;
}

const EDITED = {
  edit_id: "e1",
  taxonomy_version: 2,
  resort: "none",
  topic_ids: ["t1"],
  undo: { op: "undo", edit_id: "e1" },
};
const LENS_TOPICS = [
  { id: "t1", name: "Refund status", parent_id: null, sessions: 12480 },
  { id: "t2", name: "Orders", parent_id: null, sessions: 4100 },
  { id: "s1", name: "Late refund", parent_id: "t1", sessions: 40 },
];
const EXAMPLES = {
  total: 12480,
  next_cursor: null,
  rows: [
    {
      unit_id: "u1",
      started_at: "2026-11-30T10:00:00+00:00",
      outcome: "unresolved",
      chips: [{ key: "plan", label: "Plan", value: "free" }],
      ask: "Where is my refund?",
      broke_reply: "Your refund was issued.",
      broke_turn: 2,
      summary: "",
    },
    {
      unit_id: "u2",
      started_at: "2026-11-29T10:00:00+00:00",
      outcome: "resolved",
      chips: [],
      ask: "",
      broke_reply: "It reached your card on Monday.",
      broke_turn: null,
      summary: "Refund confirmed",
    },
  ],
};

// What the reading of a conversation found, and a conversation that broke.
const READING = {
  by_model: true,
  failure_present: true,
  title: "Refund claimed too early",
  sentence: "The agent said it was done while it was pending.",
  mode: "",
  wanted: "",
  wanted_label: "",
  did: "",
  feeling: "",
  feeling_words: "",
  signals: [],
  quotes: [{ text: "It is done.", turn: 1 }],
  broke_turn: 1,
  read_at: null,
  metrics: {},
  evals: [],
};
const BROKE = {
  unit_id: "u1",
  outcome: "unresolved",
  ask: "Where is my refund?",
  chips: [],
  diagnosis: READING,
};
// The list Prev and Next go through, as useConversationWalk gives it, with
// what the topic's list holds of the conversation that is open.
const walkOf =
  (ids, row = null) =>
  ({ id }) => {
    const index = ids.indexOf(id);
    return {
      ids,
      total: ids.length,
      index,
      stand: Math.max(index, 0),
      away: "",
      which: "",
      checked: null,
      counts: {},
      rowAt: () => row,
      nameAt: () => "",
      prevId: ids[index - 1] ?? null,
      nextId: ids[index + 1] ?? null,
      show: () => {},
    };
  };
// The address follows an opened conversation, and the page is drawn again with
// it: longer than a second on a busy machine.
configure({ asyncUtilTimeout: 10_000 });
const conversation = () => screen.getByRole("dialog", { name: "Conversation" });
// What the page handed the screen last.
const handed = () => h.screen.mock.calls.at(-1)[0];
const pressIn = (name) =>
  fireEvent.click(within(conversation()).getByRole("button", { name }));

beforeEach(() => {
  vi.clearAllMocks();
  h.walk.mockImplementation(({ id }) => walkOf([id])({ id }));
  h.mode = "model";
  h.status = "live";
  h.lenses = undefined;
  h.whyOn = true;
  h.switches = [];
  h.canRun = true;
  h.filterMounts = 0;
  h.examples = { rows: [], total: 0 };
  h.detail.mockReturnValue({ data: detail() });
  // The three examples, and the paged list behind All N.
  h.sessions.mockImplementation((pid, topicId, opts) =>
    opts?.kind === "examples"
      ? { data: h.examples }
      : { data: { rows: [], total: 0 } },
  );
  h.units.mockResolvedValue({ unit_ids: [] });
  h.edit.mockResolvedValue(EDITED);
  h.undo.mockResolvedValue({ ...EDITED, edit_id: "e2", undo: null });
  h.live.mockReturnValue({ data: { topics: LENS_TOPICS } });
});

afterEach(() => {
  vi.useRealTimers();
});

// Sets the clock for a test. Only Date is faked, so waitFor's timers still
// run; afterEach puts the real clock back.
function clockAt(time) {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(time));
}

const openMenu = () =>
  fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));

// The Undo button the last message carried, rendered as notistack would.
// Called outside act(): a render inside an open act() isn't committed until
// that act() returns, so the button wouldn't be there to click yet.
function clickUndo() {
  const [, options] = enqueueSnackbar.mock.calls.at(-1);
  render(<>{options.action("snack-1")}</>);
  fireEvent.click(screen.getAllByRole("button", { name: "Undo" }).at(-1));
}

// ?state=loading|error|empty previews the page's own states, as the hub's
// other pages do.
describe("the topic page's state previews", () => {
  it("previews its loading state", () => {
    mount({ state: "loading" });
    expect(screen.getByLabelText("Loading topic metrics")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Refund status" })).toBeNull();
  });

  it("previews its error state, and Retry leaves the preview", () => {
    mount({ state: "error" });
    expect(screen.getByText("This topic is unavailable")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(
      screen.getByRole("heading", { name: "Refund status" }),
    ).toBeVisible();
  });

  it("previews its empty state under the way back", () => {
    mount({ state: "empty" });
    expect(
      screen.getByText("No sorted sessions in this time range"),
    ).toBeVisible();
    const crumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(within(crumb).getByRole("link", { name: "Topics" })).toBeVisible();
  });
});

describe("live topic page header", () => {
  it("ends above the chat button, whose top is 124 px above the bottom", () => {
    mount();
    const crumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(roomAtEnd(crumb)).toBeGreaterThanOrEqual(124);
  });

  it("shows the Topics / lens / topic crumb with both levels linked", () => {
    clockAt(range.end);
    mount();
    const crumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    const topics = within(crumb).getByRole("link", { name: "Topics" });
    expect(topics.getAttribute("href")).toContain(
      "/dashboard/insights/p1/topics?",
    );
    const lens = within(crumb).getByRole("link", { name: "What users want" });
    expect(lens.getAttribute("href")).toContain("lens=want");
    expect(lens.getAttribute("href")).toContain("days=14");
    expect(within(crumb).getByText("Refund status")).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(
      screen.getByRole("heading", { name: "Refund status" }),
    ).toBeVisible();
  });

  it("names the kind of topic, never how it moved", () => {
    mount();
    expect(screen.getByText("No tool")).toBeVisible();
    expect(screen.queryByText("Got worse")).toBeNull();
    expect(screen.queryByText(/got_worse/)).toBeNull();
  });

  it("names where a topic came from only while it is sorting", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          chips: ["new", "from_reports"],
          first_seen_at: "2026-11-25T00:00:00+00:00",
        },
        alert: { id: "a1" },
      }),
    });
    mount();
    expect(screen.getByText("New")).toBeVisible();
    expect(screen.getByText("Alert on")).toBeVisible();
    expect(screen.queryByText("From a report")).toBeNull();
  });

  it("keeps at most two chips", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { chips: ["sorting", "from_reports"] },
        alert: { id: "a1" },
      }),
    });
    mount();
    // The design's chip: "Sorting 30 days".
    expect(screen.getByText("Sorting 30 days")).toBeVisible();
    expect(screen.getByText("From a report")).toBeVisible();
    expect(screen.queryByText("Alert on")).toBeNull();
  });

  it("shows Alert on beside the kind chip", () => {
    h.detail.mockReturnValue({
      data: detail({ topic: { chips: ["got_worse"] }, alert: { id: "a1" } }),
    });
    mount();
    expect(screen.getByText("Alert on")).toBeVisible();
    expect(screen.queryByText("Got worse")).toBeNull();
  });

  it("opens a saved explanation directly as Why it dropped", () => {
    mount();
    const why = screen.getByRole("link", { name: "Why it dropped" });
    expect(why.getAttribute("href")).toBe(
      "/dashboard/insights/p1/reports/why/e1",
    );
    expect(h.why).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Fix plan" })).toBeVisible();
  });

  it("names the cause and how sure in the Why button's tooltip", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          why: {
            explanation_id: "e1",
            clickable: true,
            cause: "Prompt v2.4",
            confidence: "likely",
          },
        },
      }),
    });
    mount();
    const why = screen.getByRole("link", { name: "Why it dropped" });
    // As the design's topic header words it: the cause, then the word.
    expect(why.getAttribute("title")).toBe("Prompt v2.4 · Likely");
  });

  it("takes the keyboard along to the plan", () => {
    const plan = document.createElement("section");
    plan.id = "fix-plan";
    plan.tabIndex = -1;
    plan.scrollIntoView = vi.fn();
    document.body.appendChild(plan);
    try {
      mount();
      const button = screen.getByRole("button", { name: "Fix plan" });
      button.focus();
      fireEvent.click(button);
      expect(plan.scrollIntoView).toHaveBeenCalled();
      expect(plan).toHaveFocus();
    } finally {
      plan.remove();
    }
  });

  it("counts the steps the plan shows in the Fix plan tooltip", async () => {
    mount();
    fireEvent.mouseOver(screen.getByRole("button", { name: "Fix plan" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "The 3-step plan below",
    );
  });

  it("moves the focus to the fix plan card from its button", () => {
    mount();
    const card = screen.getByRole("region", { name: "Close the loop" });
    const scroll = vi.fn();
    card.scrollIntoView = scroll;
    fireEvent.click(screen.getByRole("button", { name: "Fix plan" }));
    expect(scroll).toHaveBeenCalledTimes(1);
    expect(card).toHaveFocus();
  });

  it("names a saved explanation of a move for the better Why it improved", () => {
    const better = metrics.map((cell) =>
      cell.id === "measure"
        ? { ...cell, value: 0.92, previous: 0.61, delta: 0.31 }
        : cell,
    );
    h.detail.mockReturnValue({ data: detail({ metrics: better }) });
    mount();
    expect(screen.getByRole("link", { name: "Why it improved" })).toBeVisible();
    expect(screen.queryByRole("link", { name: "Why it rose" })).toBeNull();
  });

  // A saved run that found nothing moving explains nothing: the way to it
  // asks what its page asks, and the topic's own cause keeps its place.
  it("promises no why for an explanation that found no move", () => {
    const why = {
      explanation_id: "e1",
      clickable: true,
      cause: "Normal ups and downs",
      confidence: null,
      direction: null,
    };
    const root_cause = { text: "The agent asks for the order twice." };
    h.detail.mockReturnValue({ data: detail({ topic: { why, root_cause } }) });
    mount();
    const link = screen.getByRole("link", { name: "Did it change?" });
    expect(link.getAttribute("title")).toBe("Normal ups and downs");
    expect(screen.queryByRole("link", { name: /^Why it/ })).toBeNull();
    const cause = screen.getByRole("region", { name: "Why it happens" });
    expect(cause).toHaveTextContent("The agent asks for the order twice.");
    expect(cause).not.toHaveTextContent("Normal ups and downs");
  });

  it("links no saved explanation while explanations are off", () => {
    h.whyOn = false;
    mount();
    expect(screen.queryByRole("link", { name: /^Why it/ })).toBeNull();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).getByText("↓ 31 pp").closest("a")).toBeNull();
    expect(h.why).toHaveBeenCalled();
  });

  it("says beside a topic's sessions what all sessions did", () => {
    const busier = metrics.map((cell) =>
      cell.id === "sessions" ? { ...cell, hint: "all sessions +65%" } : cell,
    );
    h.detail.mockReturnValue({ data: detail({ metrics: busier }) });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    // Its own change, and right beside it theirs.
    expect(strip).toHaveTextContent(/\+6%\s*all sessions \+65%/);
    expect(within(strip).getByText("all sessions +65%")).toBeVisible();
    // Another cell's hint stays in its tooltip.
    expect(within(strip).queryByText("3% of this topic")).toBeNull();
  });

  it("offers a new explanation when none is saved", () => {
    h.detail.mockReturnValue({ data: detail({ topic: { why: null } }) });
    mount();
    expect(screen.queryByRole("link", { name: /^Why it/ })).toBeNull();
    expect(
      screen.getByRole("button", { name: "Explain this change" }),
    ).toBeVisible();
    expect(h.why).toHaveBeenCalledWith(
      expect.objectContaining({ measure: "resolution_rate", ...range }),
    );
  });

  it("explains the change against the days the page compares with", () => {
    const compare = {
      mode: "prev7",
      label: "Previous 7 days",
      start: "2026-12-04T00:00:00Z",
      end: "2026-12-11T00:00:00Z",
    };
    const data = detail({ topic: { why: null } });
    h.detail.mockReturnValue({ data: { ...data, compare } });
    mount();
    expect(h.why).toHaveBeenCalledWith(expect.objectContaining({ compare }));
  });

  // Without explanations the header keeps the design's Explain → Reports.
  it("explains the topic in Reports from the header while explanations are off", async () => {
    h.whyOn = false;
    h.units.mockResolvedValue({
      unit: "sessions",
      unit_ids: ["u1"],
      truncated: false,
    });
    mount();
    const explain = screen.getByRole("button", { name: "Explain" });
    fireEvent.mouseOver(explain);
    expect(
      await screen.findByText("New report on these 12,480 sessions"),
    ).toBeInTheDocument();
    fireEvent.click(explain);
    await waitFor(() =>
      expect(pathname()).toBe("/dashboard/insights/p1/reports"),
    );
  });

  it("leaves Explain to the explanation while explanations are on", () => {
    mount();
    expect(screen.queryByRole("button", { name: "Explain" })).toBeNull();
  });

  it("keeps Ask and New report in the ⋯ menu, not the header", () => {
    mount();
    expect(screen.queryByRole("button", { name: "New report" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
    expect(
      screen.getByRole("menuitem", { name: "Ask about it" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "New report" }),
    ).toBeInTheDocument();
  });

  // The design keeps the description off the page, in the title's tooltip.
  it("tells what the topic is about in its title's tooltip", async () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { description: "Checking whether a refund was issued." },
      }),
    });
    mount();
    expect(
      screen.queryByText("Checking whether a refund was issued."),
    ).toBeNull();
    fireEvent.mouseOver(screen.getByRole("heading", { name: "Refund status" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Checking whether a refund was issued.",
    );
  });

  it("keeps the way back and names the topic from an earlier read while it loads", () => {
    h.detail.mockReturnValue({ isLoading: true });
    const client = new QueryClient();
    client.setQueryData(["topics", "p1", "overview", { lens: "want" }], {
      topics: [
        { id: "t0", name: "Track an order" },
        { id: "t1", name: "Refund status" },
      ],
    });
    mount({ client });
    const crumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(
      within(crumb).getByRole("link", { name: "Topics" }).getAttribute("href"),
    ).toContain("/dashboard/insights/p1/topics?");
    expect(within(crumb).getByText("Refund status")).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(
      screen.getByRole("heading", { name: "Refund status" }),
    ).toBeVisible();
    // Only the numbers wait for the topic's own read.
    expect(screen.getByLabelText("Loading topic metrics")).toBeInTheDocument();
  });

  it("keeps the way back while it loads, even with no earlier read", () => {
    h.detail.mockReturnValue({ isLoading: true });
    mount();
    const crumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(within(crumb).getByRole("link", { name: "Topics" })).toBeVisible();
    expect(screen.queryByRole("heading")).toBeNull();
  });

  // The header and strip read first (part=head); the sections, whose order
  // follows the whole page's story, wait for it.
  it("draws the header and strip from the first read while the sections wait", () => {
    h.detail.mockReturnValue({
      data: detail({
        series: [],
        markers: [],
        concentration: [],
        partial: true,
      }),
      partial: true,
      isLoading: false,
    });
    mount();
    expect(
      screen.getByRole("heading", { name: "Refund status" }),
    ).toBeVisible();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).getByText("↓ 31 pp")).toBeVisible();
    expect(
      screen.getByLabelText("Loading the topic's sections"),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Loading topic metrics")).toBeNull();
    expect(h.plan).not.toHaveBeenCalled();
    expect(h.fold).not.toHaveBeenCalled();
  });

  // The fixture's range ends 2026-12-02. Ask reads "7D" and "30D" as the
  // days up to now, so they go only while the range ends about now.
  const JUST_AFTER = "2026-12-02T00:01:00.000Z";
  const HOURS_AFTER = "2026-12-02T02:00:00.000Z";
  const WEEK_AFTER = "2026-12-09T00:00:00.000Z";
  const START_7D = "2026-11-25T00:00:00.000Z";
  const START_30D = "2026-11-02T00:00:00.000Z";

  it("hands the whole topic to Ask by its date range when no filters narrow it", async () => {
    const start = START_7D;
    clockAt(JUST_AFTER);
    mount({ start });
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Ask about it" }));
    await waitFor(() => expect(pathname()).toBe("/dashboard/insights/p1/ask"));
    // The server finds the topic's sessions; no ids are read here.
    expect(h.units).not.toHaveBeenCalled();
    expect(h.ask).toHaveBeenCalledWith("p1", expect.any(Object), {
      target: "hub",
    });
    const seed = readHandoff(search().get("seed"));
    expect(seed).toMatchObject({
      unit: "sessions",
      topic: {
        lens: "want",
        topicId: "t1",
        name: "Refund status",
        total: 12480,
      },
      dateOption: "7D",
      window: [start, range.end],
      // The scope as the design names it.
      label: "Topic is Refund status · 12,480 sessions",
      source: "Topics",
      back: {
        label: "Back to topic",
        href: expect.stringContaining("/dashboard/insights/p1/topics/want/t1"),
        from: "From topic: Refund status",
      },
      // ask.js questionFor: a What users want topic asks whether it was
      // done, and Track as topic names the two sides "done", "not done".
      questions: [
        {
          answerType: "yes_no",
          question: "Did the user get “Refund status” done?",
        },
      ],
      trackNames: ["done", "not done"],
    });
    expect(seed).not.toHaveProperty("population");
    expect(seed).not.toHaveProperty("ids");
    expect(seed.writtenFrom).toBe("resolution");
    expect(seed.problem).toBe("No");
  });

  // ask.js:1282-1305: the crisp question written with the root cause, and
  // the topic's own names for its Yes and No conversations.
  it("asks the question Topics wrote with the topic's root cause", async () => {
    clockAt(JUST_AFTER);
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          root_cause: {
            text: "Refunds are marked done while the tool says pending.",
            question:
              "Did the agent say a refund was done while the tool said pending?",
            track: ["said done while pending", "status reported correctly"],
          },
        },
      }),
    });
    mount({ start: START_7D });
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Ask about it" }));
    await waitFor(() => expect(pathname()).toBe("/dashboard/insights/p1/ask"));
    const seed = readHandoff(search().get("seed"));
    expect(seed.writtenFrom).toBe("root_cause");
    // The cause showing is the answer you want less of.
    expect(seed.problem).toBe("Yes");
    expect(seed.questions).toEqual([
      {
        answerType: "yes_no",
        question:
          "Did the agent say a refund was done while the tool said pending?",
      },
    ]);
    expect(seed.trackNames).toEqual([
      "said done while pending",
      "status reported correctly",
    ]);
  });

  it("keeps the question short when the root cause wrote none", async () => {
    clockAt(JUST_AFTER);
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          root_cause: { text: "The agent says a refund is done too early." },
        },
      }),
    });
    mount({ start: START_7D });
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Ask about it" }));
    await waitFor(() => expect(pathname()).toBe("/dashboard/insights/p1/ask"));
    const seed = readHandoff(search().get("seed"));
    expect(seed.questions[0].question).toBe(
      "Did the user get “Refund status” done?",
    );
  });

  // A 30-day range ending now goes as "30D". Any other range goes as its
  // exact dates, a 7- or 30-day one opened later (a reload, a saved link)
  // too, so Ask reads the sessions the page showed, not the days up to now.
  it.each([
    ["30D", "a 30-day range ending now", START_30D, JUST_AFTER],
    ["Custom", "a 14-day range", range.start, JUST_AFTER],
    ["Custom", "an uneven range", "2026-11-20T00:00:00.000Z", JUST_AFTER],
    ["Custom", "a 7-day range that ended a week ago", START_7D, WEEK_AFTER],
    ["Custom", "a 30-day range that ended a week ago", START_30D, WEEK_AFTER],
    ["Custom", "a 7-day range that ended 2 hours ago", START_7D, HOURS_AFTER],
  ])(
    "hands the topic to Ask as %s on %s",
    async (dateOption, _, start, now) => {
      clockAt(now);
      mount({ start });
      openMenu();
      fireEvent.click(screen.getByRole("menuitem", { name: "Ask about it" }));
      await waitFor(() =>
        expect(pathname()).toBe("/dashboard/insights/p1/ask"),
      );
      const seed = readHandoff(search().get("seed"));
      expect(seed.dateOption).toBe(dateOption);
      expect(seed.window).toEqual([start, range.end]);
    },
  );

  it("hands a filtered topic's sessions to Ask by id, up to 5,000", async () => {
    h.units.mockResolvedValue({
      unit: "sessions",
      unit_ids: ["u1", "u2"],
      truncated: false,
    });
    const store = createLiveCohorts("p1", "ws");
    const cohort = store.save([{ ...panelRow }]);
    mount({ store, cohort });
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Ask about it" }));
    await waitFor(() => expect(pathname()).toBe("/dashboard/insights/p1/ask"));
    expect(h.units).toHaveBeenCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ ...range, cohort, limit: 5000 }),
      expect.any(AbortSignal),
    );
    const seed = readHandoff(search().get("seed"));
    expect(seed.population.map((row) => row.id)).toEqual(["u1", "u2"]);
    expect(seed).not.toHaveProperty("topic");
    // Every filtered session went, so the label names only the topic.
    expect(seed.label).toBe("Refund status");
  });

  it("says how many of a filtered topic go to Ask when only the newest do", async () => {
    h.units.mockResolvedValue({
      unit: "sessions",
      unit_ids: ["u1", "u2"],
      truncated: true,
    });
    const store = createLiveCohorts("p1", "ws");
    mount({ store, cohort: store.save([{ ...panelRow }]) });
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Ask about it" }));
    await waitFor(() => expect(h.ask).toHaveBeenCalled());
    const [, seed] = h.ask.mock.calls[0];
    expect(seed.label).toBe("Refund status · newest 2 of 12,480");
    expect(seed.population).toHaveLength(2);
  });

  it("says no sessions match when the filters leave the topic empty", () => {
    h.detail.mockReturnValue({
      data: detail({ topic: { sessions: 0 }, filters_note: "Tenant is x" }),
    });
    const store = createLiveCohorts("p1", "ws");
    mount({ store, cohort: store.save([{ ...panelRow }]) });
    expect(screen.getByText("No matching sessions")).toHaveAttribute(
      "title",
      "Tenant is x",
    );
    expect(screen.getByRole("button", { name: "Edit filters" })).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(search().has("cohort")).toBe(false);
  });

  it("says when a filtered topic has no retained sessions to hand to Ask", async () => {
    const store = createLiveCohorts("p1", "ws");
    mount({ store, cohort: store.save([{ ...panelRow }]) });
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Ask about it" }));
    expect(
      await screen.findByText("No retained sessions to open."),
    ).toBeVisible();
    expect(h.ask).not.toHaveBeenCalled();
  });

  it("hands a new report at most 1,000 of the topic's sessions by id", async () => {
    mount();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "New report" }));
    expect(
      await screen.findByText("No retained sessions to open."),
    ).toBeVisible();
    expect(h.units).toHaveBeenCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ ...range, limit: 1000 }),
      expect.any(AbortSignal),
    );
  });

  it("names the topic and its size in a new report when only the newest go", async () => {
    h.units.mockResolvedValue({
      unit: "sessions",
      unit_ids: ["u1", "u2"],
      truncated: true,
    });
    mount();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "New report" }));
    await waitFor(() =>
      expect(pathname()).toBe("/dashboard/insights/p1/reports"),
    );
    const seed = readHandoff(search().get("seed"));
    // Reports leads with the count handed over, so the label never repeats
    // it.
    expect(seed.label).toBe("Refund status · newest of 12,480");
    expect(seed.population.map((row) => row.id)).toEqual(["u1", "u2"]);
    expect(seed).not.toHaveProperty("topic");
    expect(h.ask).not.toHaveBeenCalled();
  });

  // The overview row's ⋯ › Explain in Reports opens the page this way.
  it("hands its sessions to a new report when opened to explain it in Reports", async () => {
    h.units.mockResolvedValue({
      unit: "sessions",
      unit_ids: ["u1", "u2"],
      truncated: false,
    });
    mount({ action: "report" });
    await waitFor(() =>
      expect(pathname()).toBe("/dashboard/insights/p1/reports"),
    );
    const seed = readHandoff(search().get("seed"));
    expect(seed.question).toBe("Why is “Refund status” unresolved?");
    expect(seed.back).toMatchObject({
      label: "Back to topic",
      from: "From Topics: What users want · Refund status",
    });
    // The way back opens the topic, not another report.
    expect(seed.back.href).not.toContain("action=");
    expect(seed.population.map((row) => row.id)).toEqual(["u1", "u2"]);
    expect(h.units).toHaveBeenCalledTimes(1);
  });
});

describe("live topic facts", () => {
  it("says it is live, how many sessions and their share, and since when", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { share: 0.07, first_seen_at: "2026-11-02T00:00:00+00:00" },
      }),
    });
    mount();
    const facts = screen.getByTestId("topic-facts");
    expect(within(facts).getByText("Live")).toBeVisible();
    expect(
      within(facts).getByText("12,480 sessions · 7% of traffic"),
    ).toBeVisible();
    expect(within(facts).getByText("Since Nov 2")).toBeVisible();
    // The kind chip still follows the facts.
    expect(within(facts).getByText("No tool")).toBeVisible();
    // Below the name, not beside it.
    const heading = screen.getByRole("heading", { name: "Refund status" });
    expect(within(heading.parentElement).queryByText("No tool")).toBeNull();
  });

  it("says nothing of live while Topics is paused", () => {
    h.status = "paused_credits";
    mount();
    expect(screen.queryByText("Live")).toBeNull();
  });

  it("says nothing of live while the topic's past sessions are sorting", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          sorting: {
            done: 1,
            total: 10,
            started_at: "2026-12-01T00:00:00+00:00",
          },
        },
      }),
    });
    mount();
    expect(screen.queryByText("Live")).toBeNull();
    expect(screen.getByText("Sorting 30 days")).toBeVisible();
  });

  it("shows a topic still sorting as its progress, with Back and Remove", async () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          sessions: 340,
          chips: ["sorting", "from_reports"],
          sorting: { done: 23, total: 100, pct: 0.23 },
        },
      }),
    });
    mount();
    const card = screen.getByRole("region", { name: "Sorting this topic" });
    expect(within(card).getByText("340 sessions match so far")).toBeVisible();
    expect(within(card).getByText("23%")).toBeVisible();
    // Its numbers wait for the sort to finish.
    expect(screen.queryByRole("region", { name: "Topic metrics" })).toBeNull();
    expect(screen.getByRole("link", { name: "Back" })).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Remove topic" }));
    await waitFor(() =>
      expect(h.edit).toHaveBeenCalledWith({
        project_id: "p1",
        lens: "want",
        op: "hide",
        topic_ids: ["t1"],
      }),
    );
  });

  it("keeps a topic being split on its normal page, with a note", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          sessions: 122,
          chips: ["sorting"],
          sorting: { done: 0, total: 1726, pct: 0 },
          origin_ref: { split_into: ["p1a", "p1b", "p1c"] },
        },
      }),
    });
    mount();
    expect(screen.getByTestId("topic-splitting")).toHaveTextContent(
      "Splitting into 3 topics. “Refund status” keeps its sessions and numbers until they finish sorting.",
    );
    // Not the added-topic progress: its numbers stay.
    expect(
      screen.queryByRole("region", { name: "Sorting this topic" }),
    ).toBeNull();
    expect(
      screen.getByRole("region", { name: "Topic metrics" }),
    ).toBeInTheDocument();
  });

  it("shows a topic just tracked from Ask as sorting, not live", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          status: "candidate",
          origin: "ask",
          sessions: 0,
          chips: ["sorting", "from_ask"],
          sorting: { done: 0, total: 0, pct: 0 },
        },
      }),
    });
    mount();
    const card = screen.getByRole("region", { name: "Sorting this topic" });
    expect(within(card).getByText("0 sessions match so far")).toBeVisible();
    // Nothing counted yet, so no percent.
    expect(within(card).queryByText("0%")).toBeNull();
    expect(screen.getByText("Sorting 30 days")).toBeVisible();
    expect(screen.getByText("From Ask")).toBeVisible();
    expect(screen.queryByText("Live")).toBeNull();
    expect(
      screen.queryByText("No sorted sessions in this time range."),
    ).toBeNull();
    expect(screen.getByRole("button", { name: "Remove topic" })).toBeVisible();
  });

  // An added topic nothing could be sorted into could only be hidden,
  // although its chip tells the person to remove it.
  it("offers Remove topic for an added topic nothing could be sorted into", async () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          name: "Price match request",
          status: "candidate",
          origin: "user",
          sessions: 0,
          chips: ["unsorted", "new"],
          sorting: null,
        },
      }),
    });
    mount();
    expect(screen.getByText("Couldn't sort")).toBeVisible();
    // It never fills, so it is not live.
    expect(screen.queryByText("Live")).toBeNull();
    expect(
      screen.getByText(/^Topics couldn't match this topic to your sessions/),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Remove topic" })).toBeVisible();
    // The page's ⋯ offers it in Hide topic's place.
    openMenu();
    expect(screen.queryByRole("menuitem", { name: "Hide topic" })).toBeNull();
    fireEvent.click(screen.getByRole("menuitem", { name: "Remove topic" }));
    await waitFor(() =>
      expect(h.edit).toHaveBeenCalledWith({
        project_id: "p1",
        lens: "want",
        op: "hide",
        topic_ids: ["t1"],
      }),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        'Removed "Price match request". Nothing was sorted into it.',
        expect.objectContaining({ variant: "success" }),
      ),
    );
  });

  it("leaves the share out when the server has none", () => {
    h.detail.mockReturnValue({ data: detail({ topic: { share: null } }) });
    mount();
    expect(
      within(screen.getByTestId("topic-facts")).getByText("12,480 sessions"),
    ).toBeVisible();
    expect(screen.queryByText(/of traffic/)).toBeNull();
  });

  it("does not call a muted alert on", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { chips: ["got_worse"] },
        alert: { id: "a1", status: "muted" },
      }),
    });
    mount();
    expect(screen.queryByText("Alert on")).toBeNull();
  });

  // The design's alert view, then Edit alert opens the editor.
  it("shows the alert from the Alert on chip, and edits it from there", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { chips: ["got_worse"] },
        alert: { id: "a1", status: "on" },
      }),
    });
    h.alerts.mockReturnValue({
      data: {
        alerts: [
          {
            id: "a1",
            kind: "measure_below",
            measure: "resolution_rate",
            threshold: 0.85,
            status: "on",
            frequency_min: 60,
            send_to: { slack: true, emails: ["ops@example.com"] },
          },
        ],
      },
    });
    mount();
    fireEvent.click(screen.getByText("Alert on"));
    const view = screen.getByRole("dialog", { name: "Alert: Refund status" });
    expect(
      within(view).getByText("Resolution rate below 85%"),
    ).toBeInTheDocument();
    expect(
      within(view).getByText("Slack, ops@example.com"),
    ).toBeInTheDocument();
    expect(within(view).getByText("On · hourly")).toBeInTheDocument();
    expect(within(view).getByTestId("alert-bullet")).toHaveTextContent(
      "61% · alert at 85%",
    );
    // Edit alert opens the Track drawer on the alert's own condition.
    fireEvent.click(within(view).getByRole("button", { name: "Edit alert" }));
    const track = screen.getByRole("dialog", {
      name: "Alert on Refund status",
    });
    expect(
      within(track).getByRole("checkbox", {
        name: "Resolution rate drops below",
      }),
    ).toBeChecked();
    expect(
      within(track).getByRole("spinbutton", {
        name: "Resolution rate drops below (%)",
      }),
    ).toHaveValue(85);
    expect(
      within(track).getByRole("button", { name: "Stop tracking" }),
    ).toBeInTheDocument();
    expect(search().get("action")).toBeNull();
  });

  it("says when an alert can't be judged yet, and changes a count where it was made", () => {
    const count = {
      id: "a1",
      kind: "volume_below",
      measure: "topic_volume",
      threshold: 9,
      status: "on",
      frequency_min: 60,
      level: { judged: false, units: 12, needed: 30, days: 14 },
    };
    h.detail.mockReturnValue({ data: detail({ alert: count }) });
    h.alerts.mockReturnValue({ data: { alerts: [count] } });
    mount();
    fireEvent.click(screen.getByText("Alert on"));
    const view = screen.getByRole("dialog", { name: "Alert: Refund status" });
    expect(
      within(view).getByText("On · too few to judge yet"),
    ).toBeInTheDocument();
    expect(view).toHaveTextContent("one quiet day would cross it");
    // The Track drawer holds rates and growth, so Close the loop's step opens.
    fireEvent.click(within(view).getByRole("button", { name: "Edit alert" }));
    expect(
      screen.queryByRole("dialog", { name: "Alert on Refund status" }),
    ).toBeNull();
    expect(search().get("action")).toBe("watch");
  });

  it.each([
    [
      { kind: "volume_below", threshold: 560, last_value: 393.86 },
      "Now394 sessions a day · alert under 560",
    ],
    [
      { kind: "volume_below", threshold: 4, last_value: 5.29 },
      "Now5.3 sessions a day · alert under 4",
    ],
    // How much it grew is no rate either; its line says it.
    [{ kind: "volume_jump", threshold: 50, last_value: 35 }, null],
  ])("reads a count as a count, not as a rate: %j", (watched, now) => {
    const alert = {
      id: "a1",
      measure: "topic_volume",
      status: "on",
      frequency_min: 60,
      level: { judged: true, units: 5514, needed: 30, days: 14 },
      ...watched,
    };
    h.detail.mockReturnValue({ data: detail({ alert }) });
    h.alerts.mockReturnValue({ data: { alerts: [alert] } });
    mount();
    fireEvent.click(screen.getByText("Alert on"));
    const view = screen.getByRole("dialog", { name: "Alert: Refund status" });
    expect(within(view).queryByTestId("alert-bullet")).toBeNull();
    expect(view).not.toHaveTextContent(/now\d+%/);
    if (now)
      expect(within(view).getByTestId("alert-count")).toHaveTextContent(now);
  });

  it("names and reads an alert by its own measure, not the page's", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { chips: ["got_worse"], lens: "short" },
        alert: { id: "a1", status: "on" },
      }),
    });
    h.alerts.mockReturnValue({
      data: {
        alerts: [
          {
            id: "a1",
            kind: "measure_above",
            measure: "resolution_rate",
            threshold: 0.9,
            status: "on",
            frequency_min: 60,
            last_value: 0.62,
            send_to: { slack: false, emails: ["ops@example.com"] },
          },
        ],
      },
    });
    mount({ lens: "short" });
    fireEvent.click(screen.getByText("Alert on"));
    const view = screen.getByRole("dialog", { name: "Alert: Refund status" });
    expect(within(view).getByTestId("alert-bullet")).toHaveTextContent(
      "Resolution rate now62% · alert at 90%",
    );
    expect(within(view).queryByText(/Ended badly/)).toBeNull();
  });

  it("reads an alert's resolution rate over the page's window, as its editor does", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          chips: ["got_worse"],
          lens: "short",
          sessions: 84,
          outcomes: { resolved: 28, unresolved: 56 },
        },
        alert: { id: "a1", status: "on" },
      }),
    });
    h.alerts.mockReturnValue({
      data: {
        alerts: [
          {
            id: "a1",
            kind: "measure_below",
            measure: "resolution_rate",
            threshold: 0.95,
            status: "on",
            frequency_min: 60,
            last_value: 0.45,
            send_to: { slack: false, emails: ["ops@example.com"] },
          },
        ],
      },
    });
    mount({ lens: "short" });
    fireEvent.click(screen.getByText("Alert on"));
    const view = screen.getByRole("dialog", { name: "Alert: Refund status" });
    expect(within(view).getByTestId("alert-bullet")).toHaveTextContent(
      "Resolution rate now33% · alert at 95%",
    );
  });

  it("opens a Which groups bar's sessions of the topic, narrowed to its group", () => {
    const TOPIC = "8f3a51c2-0000-4000-8000-000000000001";
    const concentration = [
      {
        property: { key: "plan", label: "Plan", type: "attribute" },
        kind: "measure",
        values: [
          { label: "free", v: "free", sessions: 40, value: 0.5, worse: true },
        ],
      },
    ];
    h.detail.mockReturnValue({
      data: detail({ topic: { id: TOPIC }, concentration }),
    });
    mount({ topicId: TOPIC });
    fireEvent.click(screen.getByRole("button", { name: /^free/ }));
    expect(pathname()).toBe("/dashboard/observe/p1/sessions");
    expect(search().get("topic")).toBe(`want:${TOPIC};attr.plan=free`);
  });

  it("says an empty time range in the project's own unit", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { sessions: 0 },
        unit: "traces",
        unit_label: { one: "run", many: "runs" },
      }),
    });
    mount();
    expect(
      screen.getByText("No sorted runs in this time range."),
    ).toBeInTheDocument();
  });

  it("keeps Close the loop and the alert within reach in an empty time range", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { sessions: 0 },
        alert: { id: "a1", kind: "measure_above", threshold: 0.9 },
      }),
    });
    h.alerts.mockReturnValue({ data: { alerts: [] } });
    mount({ action: "watch" });
    expect(
      screen.getByRole("region", { name: "Close the loop" }),
    ).toBeInTheDocument();
    expect(h.plan).toHaveBeenLastCalledWith(
      expect.objectContaining({ alert: expect.objectContaining({ id: "a1" }) }),
    );
    // The page's own chip opens the alert there too.
    fireEvent.click(screen.getByText("Alert on"));
    expect(
      screen.getByRole("dialog", { name: "Alert: Refund status" }),
    ).toBeInTheDocument();
  });

  it("keeps the ⋯ menu on a topic with no sessions in the time range", () => {
    h.detail.mockReturnValue({ data: detail({ topic: { sessions: 0 } }) });
    mount();
    expect(screen.queryByRole("button", { name: "Fix plan" })).toBeNull();
    openMenu();
    expect(
      screen.getByRole("menuitem", { name: "Ask about it" }),
    ).toHaveAttribute("aria-disabled", "true");
    expect(
      screen.getByRole("menuitem", { name: "Rename" }),
    ).not.toHaveAttribute("aria-disabled");
  });
});

describe("live topic changes", () => {
  // The design's Track drawer (topic.js:661-714): the rate's 14 days with
  // the alert's line, three conditions, and Create alert.
  it("opens the Track drawer from Alert me", () => {
    h.alerts.mockReturnValue({ data: { alerts: [] } });
    mount();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Alert me" }));
    const track = screen.getByRole("dialog", {
      name: "Alert me on Refund status",
    });
    for (const name of [
      "Resolution rate drops below",
      "Sessions grow more than",
    ]) {
      expect(within(track).getByRole("checkbox", { name })).toBeChecked();
    }
    expect(
      within(track).getByRole("checkbox", {
        name: "Resolution rate is back above",
      }),
    ).toBeInTheDocument();
    expect(
      within(track).getByRole("button", { name: "Create alert" }),
    ).toBeInTheDocument();
    // The chart draws the line being set, over the page's 14 days.
    const chart = h.chart.mock.calls.at(-1)[0];
    expect(chart.threshold.label).toMatch(/^Alert below \d+%$/);
    expect(search().get("action")).toBeNull();
  });

  it("names the alert item Edit alert once an alert watches the topic", () => {
    h.detail.mockReturnValue({ data: detail({ alert: { id: "a1" } }) });
    mount();
    openMenu();
    expect(
      screen.getByRole("menuitem", { name: "Edit alert" }),
    ).toBeInTheDocument();
  });

  it("renames the topic in place", async () => {
    mount();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Rename" }));
    const dialog = await screen.findByRole("dialog", { name: "Rename topic" });
    fireEvent.change(within(dialog).getByLabelText("Name"), {
      target: { value: "Refund state" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Rename" }));
    await waitFor(() =>
      expect(h.edit).toHaveBeenCalledWith({
        project_id: "p1",
        lens: "want",
        op: "rename",
        topic_ids: ["t1"],
        name: "Refund state",
      }),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        'Renamed to "Refund state" in Insights and in its alerts.',
        expect.objectContaining({ variant: "success" }),
      ),
    );
    expect(pathname()).toBe("/dashboard/insights/p1/topics/want/t1");
  });

  it("shows the new name in the title and crumb before the re-read, and takes it back on a failure", async () => {
    let settle;
    h.edit.mockReturnValue(
      new Promise((resolve, reject) => {
        settle = { resolve, reject };
      }),
    );
    mount();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Rename" }));
    const dialog = await screen.findByRole("dialog", { name: "Rename topic" });
    fireEvent.change(within(dialog).getByLabelText("Name"), {
      target: { value: "Refund state" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Rename" }));
    // Still waiting on the server (the dialog is still open, so the page
    // behind it is hidden from the accessibility tree): the page already
    // reads the new name.
    expect(
      await screen.findByRole("heading", {
        name: "Refund state",
        hidden: true,
      }),
    ).toBeInTheDocument();
    expect(
      within(
        screen.getByRole("navigation", { name: "Breadcrumb", hidden: true }),
      ).getByText("Refund state"),
    ).toBeInTheDocument();
    await act(async () => {
      settle.reject({ response: { status: 409 } });
    });
    expect(
      await screen.findByRole("heading", {
        name: "Refund status",
        hidden: true,
      }),
    ).toBeInTheDocument();
  });

  // QA: after Undo the title read the old name, then the undone one again
  // for about 3 s (a read that left before the Undo landed after a fresher
  // one), then the old name.
  it("keeps the name Undo put back while an older read lands", async () => {
    mount();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Rename" }));
    const dialog = await screen.findByRole("dialog", { name: "Rename topic" });
    fireEvent.change(within(dialog).getByLabelText("Name"), {
      target: { value: "Refund state" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    // The re-read after the rename.
    h.detail.mockReturnValue({
      data: detail({ topic: { name: "Refund state" } }),
    });
    clickUndo();
    await waitFor(() => expect(h.undo).toHaveBeenCalled());
    // The page draws again on any change of its own: here, opening and
    // closing its menu.
    const redraw = () => {
      const button = screen.getByRole("button", {
        name: "More topic actions",
        hidden: true,
      });
      fireEvent.click(button);
      const menu = screen.getAllByRole("menu", { hidden: true }).at(-1);
      fireEvent.keyDown(menu, { key: "Escape" });
    };
    // A fresh read with the old name, then an older one with the new.
    h.detail.mockReturnValue({ data: detail() });
    redraw();
    h.detail.mockReturnValue({
      data: detail({ topic: { name: "Refund state" } }),
    });
    redraw();
    expect(
      await screen.findByRole("heading", {
        name: "Refund status",
        hidden: true,
      }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { name: "Refund state", hidden: true }),
    ).toBeNull();
  });

  it("merges into another top-level topic and follows it there, and Undo comes back", async () => {
    mount();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Merge into…" }));
    const dialog = await screen.findByRole("dialog", {
      name: 'Merge "Refund status" into…',
    });
    expect(h.live).toHaveBeenCalledWith(
      "overview",
      { project_id: "p1", lens: "want", ...range },
      true,
    );
    // Not itself, and not a sub-topic.
    expect(within(dialog).queryByText("Late refund")).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: /Orders/ }));
    await waitFor(() =>
      expect(pathname()).toBe("/dashboard/insights/p1/topics/want/t2"),
    );
    expect(h.edit).toHaveBeenCalledWith({
      project_id: "p1",
      lens: "want",
      op: "merge",
      topic_ids: ["t1"],
      into: "t2",
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      'Merged "Refund status" into "Orders". Its sessions count there now.',
      expect.objectContaining({ variant: "success" }),
    );
    clickUndo();
    await waitFor(() =>
      expect(pathname()).toBe("/dashboard/insights/p1/topics/want/t1"),
    );
    expect(h.undo).toHaveBeenCalledWith({
      project_id: "p1",
      lens: "want",
      edit_id: "e1",
    });
  });

  it("splits along the sub-topics and goes back to the list", async () => {
    const sub = (id, name, sessions) => ({
      id,
      name,
      sessions,
      outcomes: {
        resolved: sessions,
        partial: 0,
        escalated: 0,
        unresolved: 0,
        unclear: 0,
      },
      measure: { value: 1 },
    });
    h.detail.mockReturnValue({
      data: detail({
        subtopics: [
          sub("s1", "Late refund", 40),
          sub("s2", "Refund amount", 30),
        ],
      }),
    });
    mount();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Split" }));
    const dialog = await screen.findByRole("dialog", {
      name: 'Split "Refund status"',
    });
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Split into 2" }),
    );
    await waitFor(() =>
      expect(pathname()).toBe("/dashboard/insights/p1/topics"),
    );
    expect(h.edit).toHaveBeenCalledWith({
      project_id: "p1",
      lens: "want",
      op: "split",
      topic_ids: ["t1"],
      parts: [
        { name: "Late refund", sub_topic_id: "s1" },
        { name: "Refund amount", sub_topic_id: "s2" },
      ],
    });
    expect(search().get("lens")).toBe("want");
  });

  it("hides the topic and goes back to the list, and Undo brings it back", async () => {
    mount();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Hide topic" }));
    await waitFor(() =>
      expect(pathname()).toBe("/dashboard/insights/p1/topics"),
    );
    expect(h.edit).toHaveBeenCalledWith({
      project_id: "p1",
      lens: "want",
      op: "hide",
      topic_ids: ["t1"],
    });
    // topic.js:875-881: where to find it again.
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      'Hid "Refund status". Its sessions still count in the totals. Find it again under Edit topics.',
      expect.objectContaining({ variant: "success" }),
    );
    clickUndo();
    await waitFor(() =>
      expect(pathname()).toBe("/dashboard/insights/p1/topics/want/t1"),
    );
  });

  it("says a topic a person added was removed when it is hidden", async () => {
    h.edit.mockResolvedValue({ ...EDITED, resort: "queued" });
    mount();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Hide topic" }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        'Removed "Refund status" from the Topics list.',
        expect.objectContaining({ variant: "success" }),
      ),
    );
  });

  it("says a hidden topic is hidden, and Show it shows it again", async () => {
    h.detail.mockReturnValue({ data: detail({ topic: { hidden: true } }) });
    mount();
    const banner = screen
      .getByText(/^Hidden from the Topics list/)
      .closest(".MuiAlert-root");
    expect(banner).toHaveTextContent(
      "Hidden from the Topics list. Its sessions still count in the totals.",
    );
    fireEvent.click(within(banner).getByRole("button", { name: "Show it" }));
    await waitFor(() =>
      expect(h.edit).toHaveBeenCalledWith({
        project_id: "p1",
        lens: "want",
        op: "unhide",
        topic_ids: ["t1"],
      }),
    );
    openMenu();
    expect(
      screen.getByRole("menuitem", { name: "Show topic" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Hide topic" })).toBeNull();
  });

  it("offers Unmerge on a merged topic's notice", async () => {
    h.detail.mockReturnValue({
      data: detail({ topic: { merged_into: { id: "t2", name: "Orders" } } }),
    });
    mount();
    // The page keeps its breadcrumb and name, with the design's banner.
    expect(
      screen.getByRole("heading", { name: "Refund status" }),
    ).toBeVisible();
    expect(screen.getByTestId("merged-banner")).toHaveTextContent(
      "Merged into “Orders”. Its sessions count there now.",
    );
    expect(screen.getByRole("link", { name: "Open it" })).toHaveAttribute(
      "href",
      expect.stringContaining("/topics/want/t2"),
    );
    fireEvent.click(screen.getByRole("button", { name: "Unmerge" }));
    await waitFor(() =>
      expect(h.edit).toHaveBeenCalledWith({
        project_id: "p1",
        lens: "want",
        op: "unmerge",
        topic_ids: ["t1"],
      }),
    );
  });

  it("offers no Unmerge or changes to someone who can't change topics", () => {
    h.canRun = false;
    h.detail.mockReturnValue({
      data: detail({ topic: { merged_into: { id: "t2", name: "Orders" } } }),
    });
    mount();
    expect(screen.queryByRole("button", { name: "Unmerge" })).toBeNull();
  });

  it("says why a change was refused, and stays on the topic", async () => {
    h.edit.mockRejectedValue({
      statusCode: 409,
      code: "still_sorting",
      message: "This topic is still sorting.",
    });
    mount();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Hide topic" }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "This topic is still sorting.",
        { variant: "error" },
      ),
    );
    expect(pathname()).toBe("/dashboard/insights/p1/topics/want/t1");
  });

  it("keeps Split off on a grouping whose topics come from its list", () => {
    h.lenses = [{ id: "want", name: "What users want", mode: "list" }];
    mount();
    openMenu();
    expect(screen.getByRole("menuitem", { name: "Split" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });
});

describe("a new topic's metric strip", () => {
  const nothingBefore = metrics.map((cell) => ({
    ...cell,
    previous: null,
    delta: null,
    significant: false,
  }));

  it("says New where a change would be, with nothing to compare", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { chips: ["new"], first_seen_at: "2026-11-25T00:00:00+00:00" },
        metrics: nothingBefore,
      }),
    });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).getAllByText("New")).toHaveLength(metrics.length);
  });

  it("says nothing of New for an older topic, or with Compare off", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { first_seen_at: "2026-10-01T00:00:00+00:00" },
        metrics: nothingBefore,
      }),
    });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).queryByText("New")).toBeNull();
  });

  // Where the project's own sessions start this week, every topic was first
  // seen this week: the server calls none of them new.
  it("says nothing of New where only the project is", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { chips: [], first_seen_at: "2026-11-26T00:00:00+00:00" },
        metrics: nothingBefore,
      }),
    });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).queryByText("New")).toBeNull();
    expect(screen.getByText("Since Nov 26")).toBeVisible();
  });
});

describe("live topic metric strip", () => {
  // Each chip is written as the design writes a change: points on a rate
  // ("↓ 31 pp"), and the relative change on money ("↑ 17%") and on a count.
  // One the server can't tell from noise takes a sign for its arrow ("+6%");
  // money, which nothing tests, keeps it, in grey.
  it("draws a colour only on the changes that were tested", async () => {
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).getByText("12,480")).toBeVisible();
    expect(within(strip).getByText("61%")).toBeVisible();
    const drop = within(strip).getByText("↓ 31 pp");
    expect(drop.closest(".MuiChip-root")).toHaveClass("MuiChip-colorError");
    // The resolution drop opens its saved explanation.
    expect(drop.closest("a").getAttribute("href")).toBe(
      "/dashboard/insights/p1/reports/why/e1",
    );
    // $0.042 → $0.049: as a share of what it was, so it reads next to
    // "$0.049" (a difference of $0.0070 can't be read off the values).
    const cost = within(strip).getByText("↑ 17%");
    expect(cost.closest(".MuiChip-root")).toHaveClass("MuiChip-colorDefault");
    expect(cost.closest("a")).toBeNull();
    fireEvent.mouseOver(cost);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Up 17% vs .*before\)\. Not tested, so it may be chance$/,
    );
    // Sessions and users never take a colour on this lens.
    const volume = within(strip).getAllByText("+6%");
    expect(volume).toHaveLength(2);
    expect(within(strip).getAllByText(/^[↑↓]/)).toHaveLength(2);
    volume.forEach((chip) => {
      expect(chip.closest(".MuiChip-root")).not.toHaveClass(
        "MuiChip-colorError",
      );
      expect(chip.closest(".MuiChip-root")).not.toHaveClass(
        "MuiChip-colorSuccess",
      );
    });
    // Escalated moves by its share, in points.
    const escalated = within(strip).getByText("+1 pp");
    expect(escalated.closest(".MuiChip-root")).not.toHaveClass(
      "MuiChip-colorError",
    );
    expect(screen.queryByText(/Previous ·/)).toBeNull();
  });

  // As the design's chips do under a filter: the saved explanation opens,
  // worked out on every session, and the tooltip says so.
  it("says a filtered change opens its saved explanation unfiltered", () => {
    const store = createLiveCohorts("p1", "ws");
    mount({ store, cohort: store.save([{ ...panelRow }]) });
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    const drop = within(strip).getByText("↓ 31 pp").closest("a");
    expect(drop.getAttribute("href")).toBe(
      "/dashboard/insights/p1/reports/why/e1",
    );
    expect(drop.getAttribute("aria-label")).toMatch(
      /See why this changed: Not sure yet\. Opens the explanation for all sessions\. Your filters are not applied there\.$/,
    );
  });

  it("shows a rate's move under half a point as the lists do", () => {
    h.detail.mockReturnValue({
      data: detail({
        metrics: [
          {
            ...metrics[1],
            value: 0.614,
            previous: 0.61,
            delta: 0.004,
            significant: false,
          },
          { ...metrics[3], delta: 0 },
        ],
      }),
    });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    // "+<1 pp", as deltaText writes it, never a "–" that says no change.
    const small = within(strip).getByText("+<1 pp");
    expect(small.closest(".MuiChip-root")).not.toHaveClass(
      "MuiChip-colorSuccess",
    );
    expect(small.closest(".MuiChip-root")).not.toHaveClass(
      "MuiChip-colorError",
    );
    // A rate that did not move at all still reads "–".
    expect(within(strip).getByText("–")).toBeInTheDocument();
  });

  // 54.2% to 58.1% on 2,201 sessions is real, and under the list's 5 points.
  it("says that a real change too small to call one is small", async () => {
    const small = {
      ...metrics[1],
      value: 0.581,
      previous: 0.542,
      delta: 0.039,
      significant: false,
    };
    const measure = { ...small, q: 0.007 };
    h.detail.mockReturnValue({
      data: detail({ topic: { measure }, metrics: [small] }),
    });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    fireEvent.mouseOver(within(strip).getByText("+4 pp"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /before\)\. A small change/,
    );
  });

  // The page has a test's answer for the measure alone. Of another rate, 10% to
  // 60% on 20 sessions is far beyond chance and grey for being too few.
  it("does not call a large change of another rate the usual ups and downs", async () => {
    const escalated = {
      id: "escalated",
      label: "Escalated",
      value: 12,
      previous: 10,
      delta: 0.5,
      delta_unit: "pct",
      significant: false,
      unit: "count",
      higher_is_better: false,
    };
    h.detail.mockReturnValue({ data: detail({ metrics: [escalated] }) });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    fireEvent.mouseOver(within(strip).getByText("+50 pp"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /before\)\. Not clearly a change$/,
    );
  });

  // How many sessions there were has a rule of its own (Grew, Fewer): a topic
  // up 119% was said to be within the usual ups and downs.
  it("says of a count its figures alone", async () => {
    const grown = { ...metrics[0], value: 79, previous: 36, delta: 1.19 };
    h.detail.mockReturnValue({ data: detail({ metrics: [grown] }) });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    fireEvent.mouseOver(within(strip).getByText("+119%"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Up 119% vs .*\(36 before\)$/,
    );
  });

  it("writes a score's change as its amount", () => {
    h.detail.mockReturnValue({
      data: detail({
        metrics: [
          {
            id: "measure",
            label: "Sentiment",
            value: 3.9,
            previous: 3.6,
            delta: 3.9 / 3.6 - 1,
            significant: true,
            unit: "score",
            higher_is_better: true,
          },
        ],
      }),
    });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    const chip = within(strip).getByText("↑ 0.30");
    // Nothing tests a score, whatever a kept answer says of it.
    expect(chip.closest(".MuiChip-root")).toHaveClass("MuiChip-colorDefault");
    // Its chart names the days it draws, whatever the time range.
    expect(
      screen.getByRole("heading", { name: "Sentiment · Nov 18 to Dec 1" }),
    ).toBeVisible();
  });

  it("says what the changes are against", () => {
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(
      within(strip).getByText("Changes are against the previous 7 days."),
    ).toBeVisible();
  });

  it("names the server's compare window under the chips", () => {
    h.detail.mockReturnValue({
      data: detail({
        compare: {
          mode: "prev7",
          label: "Same day last week",
          start: "2026-11-24T00:00:00+00:00",
          end: "2026-11-25T00:00:00+00:00",
          marker: null,
        },
      }),
    });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).getByText("vs Same day last week")).toBeVisible();
    expect(within(strip).queryByText(/Changes are against/)).toBeNull();
    // The chart's figures say the same window.
    expect(h.chart.mock.calls.at(-1)[0].period.tip).toContain(
      "same day last week",
    );
  });

  it("shows no chip when there is nothing to compare with", () => {
    h.detail.mockReturnValue({
      data: detail({
        metrics: metrics.map((cell) => ({
          ...cell,
          previous: null,
          delta: null,
        })),
      }),
    });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).queryByText(/[↑↓]/)).toBeNull();
    expect(within(strip).queryByText(/Changes are against/)).toBeNull();
  });
});

describe("live topic chart", () => {
  it("draws the attributed release on the day it shipped", () => {
    mount();
    const { series: drawn, marker } = h.chart.mock.calls.at(-1)[0];
    expect(drawn).toHaveLength(14);
    // With explanations on, the release's label opens its explanation; a
    // recorded release names its day, not when a sample first saw it.
    expect(marker).toEqual({
      cohorts: [
        { date: "2026-11-18", label: "Before" },
        {
          date: "2026-11-24",
          label: "Prompt v2.4",
          release: true,
          onOpen: expect.any(Function),
        },
      ],
    });
  });

  it("opens the explanation saved for a release from its label, not a new one", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          why: {
            explanation_id: "e1",
            clickable: true,
            cause: "Prompt v2.4 says done while pending",
          },
        },
        markers: [
          {
            id: "8a6d1a4e-5b0c-4f7e-9d2a-1c3b5e7f9a0b",
            name: "Prompt v2.4",
            at: "2026-11-24T10:00:00+00:00",
            kind: "release",
            attributed: true,
            rule: "rate_gap",
          },
        ],
      }),
    });
    mount();
    const { marker } = h.chart.mock.calls.at(-1)[0];
    act(() => marker.cohorts[1].onOpen());
    expect(pathname()).toBe("/dashboard/insights/p1/reports/why/e1");
  });

  it("heads the chart with the period's figures, not its first and last days", () => {
    mount();
    const props = h.chart.mock.calls.at(-1)[0];
    // 92% → 61%, as the strip's chip says; the chart's days run 92% → 61%
    // here too, but on real data its first day is not the period's rate.
    expect(props.period).toMatchObject({ from: 0.92, to: 0.61, worse: true });
    expect(props.period.tip).toContain("the previous 7 days");
    expect(props.fit).toBe(true);
    expect(props.smooth).toBe(true);
    // The bars are the project's units, on a chart as tall as the design's.
    expect(props.volumeName).toBe("Sessions");
    expect(props.plotHeight).toBe(240);
  });

  it("heads the chart with no figures when the move is not significant", () => {
    h.detail.mockReturnValue({
      data: detail({
        metrics: metrics.map((cell) =>
          cell.id === "measure" ? { ...cell, significant: false } : cell,
        ),
      }),
    });
    mount();
    const props = h.chart.mock.calls.at(-1)[0];
    expect(props.period).toBeUndefined();
    // Nor the first and last days in their place.
    expect(props.endpoints).toBe(false);
  });

  it("captions a move with the release it followed", () => {
    mount();
    const props = h.chart.mock.calls.at(-1)[0];
    expect(props.period.tip).toContain(
      "Resolution rate fell from 92% to 61% after Prompt v2.4 on Nov 24.",
    );
    expect(props.title).toBe("Resolution rate over time");
    expect(props.lineName).toBe("Resolved");
    // A topic that held shows no "20% → 20%".
    expect(
      chartPeriod(
        { label: "Ended badly", unit: "pct", value: 0.2, previous: 0.2 },
        "the previous 7 days",
      ),
    ).toBeUndefined();
  });

  it("draws an alert's line on the chart", () => {
    h.detail.mockReturnValue({
      data: detail({
        alert: {
          id: "a1",
          threshold: 0.85,
          measure: "resolution_rate",
          kind: "measure_below",
          status: "on",
        },
      }),
    });
    mount();
    expect(h.chart.mock.calls.at(-1)[0].threshold).toEqual({
      value: 0.85,
      label: "Alert below 85%",
    });
  });

  it("draws no alert line for a muted alert or another kind", () => {
    h.detail.mockReturnValue({
      data: detail({
        alert: {
          id: "a1",
          threshold: 50,
          measure: "resolution_rate",
          kind: "volume_jump",
          status: "on",
        },
      }),
    });
    mount();
    expect(h.chart.mock.calls.at(-1)[0].threshold).toBeNull();
  });

  it("draws no alert line for another measure's alert", () => {
    h.detail.mockReturnValue({
      data: detail({
        alert: {
          id: "a1",
          threshold: 0.85,
          measure: "satisfied_share",
          kind: "measure_below",
          status: "on",
        },
      }),
    });
    mount();
    expect(h.chart.mock.calls.at(-1)[0].threshold).toBeNull();
  });

  it("draws any rate over time, not only the resolution rate", () => {
    h.detail.mockReturnValue({
      data: detail({
        metrics: metrics.map((cell) =>
          cell.id === "measure" ? { ...cell, label: "Ended badly" } : cell,
        ),
      }),
    });
    mount({ measure: "ended_badly" });
    const props = h.chart.mock.calls.at(-1)[0];
    expect(props.title).toBe("Ended badly over time");
    expect(props.lineName).toBe("Ended");
  });

  it("orders a falls-short story by lens, as the design does", () => {
    expect(storyOrder("silent", "short")[0]).toBe("bd");
    expect(storyOrder("falls_short", "short")[0]).toBe("loop");
    expect(storyOrder("concentrated", "short")[0]).toBe("loop");
    expect(storyOrder("concentrated", "want")[0]).toBe("time");
    expect(storyOrder("default", "want")[0]).toBe("time");
  });

  it("names the days the chart draws, whatever the time range", () => {
    h.detail.mockReturnValue({ data: detail({ series_days: 14 }) });
    mount({ start: "2026-12-01T00:00:00.000Z" });
    expect(screen.getByTestId("topic-chart-span")).toHaveTextContent(
      "Daily, Nov 18 to Dec 1, whatever the time range",
    );
    expect(h.chart.mock.calls.at(-1)[0].series).toHaveLength(14);
  });

  // A day with a session or two reads 0% or 100%: it keeps its volume and
  // draws no rate, so the line shows no swing that isn't there, and the page
  // says why a day has none. Filtered or not.
  it.each([false, true])(
    "draws no rate for a day with only a few sessions (filtered: %s)",
    (filtered) => {
      const thin = series.map((day, i) =>
        i === 3 ? { ...day, sessions: 1, measure: 0 } : day,
      );
      h.detail.mockReturnValue({ data: detail({ series: thin }) });
      const store = createLiveCohorts("p1", "ws");
      mount(filtered ? { store, cohort: store.save([{ ...panelRow }]) } : {});
      const drawn = h.chart.mock.calls.at(-1)[0].series;
      expect(drawn[3]).toMatchObject({
        sessions: 1,
        resolution: null,
        thin: true,
      });
      expect(drawn[4].resolution).toBe(0.92);
      expect(screen.getByTestId("topic-chart-span")).toHaveTextContent(
        "days of fewer than 5 sessions are too few for a rate",
      );
    },
  );

  // Forty sessions a day, two of them scored by the eval the page shows: the
  // rate of two says as little as a day of two sessions does.
  it("draws no rate for a busy day with only a few readings", () => {
    const sampled = series.map((day, i) => ({
      ...day,
      sessions: 40,
      measure: i === 3 ? 0 : day.measure,
      readings: i === 3 ? 2 : 40,
    }));
    h.detail.mockReturnValue({ data: detail({ series: sampled }) });
    mount();
    const drawn = h.chart.mock.calls.at(-1)[0].series;
    expect(drawn[3]).toMatchObject({
      sessions: 40,
      resolution: null,
      thin: true,
    });
    expect(drawn[4].resolution).toBe(0.92);
    expect(screen.getByTestId("topic-chart-span")).toHaveTextContent(
      "days of fewer than 5 sessions with a reading are too few for a rate",
    );
  });

  it("draws no marker when no release is attributed", () => {
    h.detail.mockReturnValue({
      data: detail({
        markers: [
          {
            id: "m1",
            name: "Prompt v2.4",
            at: "2026-11-24T10:00:00+00:00",
            attributed: false,
          },
        ],
      }),
    });
    mount();
    expect(h.chart.mock.calls.at(-1)[0].marker).toBeNull();
  });

  it("draws a change marked as expected as a named break", () => {
    h.detail.mockReturnValue({
      data: detail({
        markers: [
          {
            id: "m1",
            name: "Prompt v2.4",
            at: "2026-11-24T10:00:00+00:00",
            kind: "release",
            attributed: false,
          },
          {
            id: "x1",
            name: "Tone v4",
            at: "2026-11-24T10:00:00+00:00",
            kind: "expected",
            attributed: false,
          },
        ],
      }),
    });
    mount();
    const { cohorts } = h.chart.mock.calls.at(-1)[0].marker;
    expect(cohorts.map((cohort) => cohort.label)).toEqual([
      "Before",
      "Tone v4 · marked as expected",
    ]);
    // A mark opens no explanation of its own.
    expect(cohorts[1].onOpen).toBeUndefined();
    // Nor is the move credited to it: the head's caption names no release.
    const { tip } = h.chart.mock.calls.at(-1)[0].period;
    expect(tip).not.toContain("after Tone v4");
    expect(tip).not.toContain("marked as expected");
  });

  // It reached every topic that day, recorded as a release or not.
  it("marks the day a model took another's place, and credits it with nothing", () => {
    h.switches = [
      { id: "s", name: "gpt-4o → gpt-5.1", t: Date.parse("2026-11-24T01:00Z") },
      { id: "o", name: "gpt-4 → gpt-4o", t: Date.parse("2026-01-01T01:00Z") },
    ];
    h.detail.mockReturnValue({ data: detail({ markers: [] }) });
    mount();
    const { marker, period } = h.chart.mock.calls.at(-1)[0];
    expect(marker.cohorts.map((group) => group.label)).toEqual([
      "Before",
      "gpt-4o → gpt-5.1",
    ]);
    expect(marker.cohorts[1].date).toContain("2026-11-24");
    expect(marker.cohorts[1].onOpen).toBeUndefined();
    expect(period.tip).not.toContain("gpt-5.1");
    cleanup();
    // On a release's own day the line names both.
    h.detail.mockReturnValue({ data: detail() });
    mount();
    expect(h.chart.mock.calls.at(-1)[0].marker.cohorts[1].label).toBe(
      "Prompt v2.4 + gpt-4o → gpt-5.1",
    );
  });

  it("credits the release, under its own name, past a change marked as expected", () => {
    expect(
      captionRelease({
        cohorts: [
          { date: "2026-11-20", label: "Before" },
          {
            date: "2026-11-22",
            label: "Tone v4 · marked as expected",
            release: true,
            expected: true,
          },
          { date: "2026-11-24", label: "Prompt v2.4", release: true },
        ],
      }),
    ).toMatchObject({ date: "2026-11-24", label: "Prompt v2.4" });
    expect(
      captionRelease({
        cohorts: [
          { date: "2026-11-20", label: "Before" },
          { date: "2026-11-22", label: "x", release: true, expected: true },
        ],
      }),
    ).toBeNull();
    expect(captionRelease(null)).toBeNull();
  });

  it("leads the alert view with the measure alert of a two-condition alert", () => {
    const jump = { id: "j", kind: "volume_jump", threshold: 50 };
    const below = {
      id: "b",
      kind: "measure_below",
      measure: "resolution_rate",
      threshold: 0.5,
    };
    // Newest first: the growth alert was saved last.
    expect(leadAlert([jump, below], "resolution_rate")).toBe(below);
    expect(leadAlert([jump], "resolution_rate")).toBe(jump);
    // One on the page's measure comes before one on another.
    const other = { ...below, id: "o", measure: "ended_badly" };
    expect(leadAlert([other, below], "resolution_rate")).toBe(below);
    expect(leadAlert([], "resolution_rate")).toBeUndefined();
  });

  it("orders the sections by the topic's story", () => {
    const concentration = [
      {
        property: { key: "plan", label: "Plan" },
        kind: "measure",
        values: [{ label: "free", sessions: 40, value: 0.5, worse: true }],
      },
    ];
    h.detail.mockReturnValue({ data: detail({ concentration }) });
    mount();
    const after = (a, b) =>
      Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    const chart = screen.getByRole("region", {
      name: "Resolution rate over time",
    });
    const plan = screen.getByRole("region", { name: "Close the loop" });
    const where = screen.getByRole("group", { name: "Plan" });
    expect(after(chart, plan)).toBe(true);
    expect(after(plan, where)).toBe(true);
  });

  // The design (topic.js) leads a topic of Where AI falls short with Close
  // the loop, then the breakdown, then the chart.
  it.each(["concentrated", "falls_short"])(
    "leads a %s topic of Where AI falls short with Close the loop",
    (story) => {
      const concentration = [
        {
          property: { key: "plan", label: "Plan" },
          kind: "incidence",
          values: [{ label: "free", sessions: 40, value: 0.5, worse: true }],
        },
      ];
      h.detail.mockReturnValue({
        data: detail({
          topic: { lens: "short", name: "Said done but the tool failed" },
          lens: { id: "short", name: "Where AI falls short" },
          concentration,
          story,
        }),
      });
      mount({ lens: "short" });
      const after = (a, b) =>
        Boolean(
          a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING,
        );
      const plan = screen.getByRole("region", { name: "Close the loop" });
      const where = screen.getByRole("region", { name: "Breakdown" });
      const chart = screen.getByRole("region", {
        name: "Resolution rate over time",
      });
      expect(after(plan, where)).toBe(true);
      expect(after(where, chart)).toBe(true);
    },
  );

  it.each(["concentrated", "falls_short"])(
    "puts the chart and Close the loop before the breakdown on a %s topic",
    (story) => {
      const concentration = [
        {
          property: { key: "plan", label: "Plan" },
          kind: "measure",
          values: [{ label: "free", sessions: 40, value: 0.5, worse: true }],
        },
      ];
      h.detail.mockReturnValue({ data: detail({ concentration, story }) });
      mount();
      const after = (a, b) =>
        Boolean(
          a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING,
        );
      const chart = screen.getByRole("region", {
        name: "Resolution rate over time",
      });
      const plan = screen.getByRole("region", { name: "Close the loop" });
      const where = screen.getByRole("region", { name: "Breakdown" });
      expect(after(chart, plan)).toBe(true);
      expect(after(plan, where)).toBe(true);
    },
  );

  it("leads with where it happens on a silent failure", () => {
    const concentration = [
      {
        property: { key: "plan", label: "Plan" },
        kind: "measure",
        values: [{ label: "free", sessions: 40, value: 0.5, worse: true }],
      },
    ];
    h.detail.mockReturnValue({
      data: detail({ concentration, story: "silent" }),
    });
    mount();
    const chart = screen.getByRole("region", {
      name: "Resolution rate over time",
    });
    const where = screen.getByRole("group", { name: "Plan" });
    expect(
      where.compareDocumentPosition(chart) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });
});

describe("live topic breakdown", () => {
  const concentration = [
    {
      property: { key: "prompt_version", label: "Prompt version" },
      kind: "incidence",
      answer: "v2.4 12% vs 4%",
      worst: { label: "v2.4", value: 0.12, rest: 0.04, sessions: 8146 },
      values: [
        { label: "v2.4", sessions: 8146, value: 0.12, worse: true },
        { label: "v2.3", sessions: 1411, value: 0.04, worse: false },
      ],
    },
  ];
  const signals = {
    reasked: { rate: 0.16, project_rate: 0.09 },
    corrected: { rate: 0.1, project_rate: 0.1 },
  };
  const cross_lens = [
    {
      lens: "short",
      topic_id: "s1",
      name: "Said it was done but the tool failed",
      sessions: 2870,
      share: 0.23,
      usual_share: 0.05,
      high: true,
    },
  ];

  it("is one card with a tab for each way it breaks the topic down", () => {
    h.detail.mockReturnValue({
      data: detail({ concentration, signals, cross_lens }),
    });
    mount();
    const card = screen.getByRole("region", { name: "Breakdown" });
    expect(
      within(card).getByRole("button", { name: "Which groups" }),
    ).toHaveAttribute("aria-pressed", "true");
    // An incidence card says what its share is, and gives the answer, the
    // worse value in red, as bars.
    expect(
      within(card).getByText(
        "Share of each value’s sessions that hit this, by group",
      ),
    ).toBeVisible();
    expect(within(card).getByTestId("group-answer")).toHaveTextContent(
      "v2.4: 12% vs 4%",
    );
    const group = within(card).getByRole("group", { name: "Prompt version" });
    expect(within(group).getByText("v2.4")).toBeVisible();
    expect(within(group).getByText("v2.3")).toBeVisible();
    // The gap is a "+N" chip: red at 5 points or more over the average.
    fireEvent.click(
      within(card).getByRole("button", { name: "What users did" }),
    );
    expect(within(card).getByText("Re-asked")).toBeVisible();
    expect(within(card).getByText("+7")).toBeVisible();
    expect(within(card).getByText("±0")).toBeVisible();
    // A bar is drawn in red, so the key says what red is.
    expect(
      within(card).getByText("Topic, 5 or more points above average"),
    ).toBeVisible();
    fireEvent.click(within(card).getByRole("button", { name: "Falls short" }));
    expect(
      within(card).getByText("Said it was done but the tool failed"),
    ).toBeVisible();
  });

  it("opens the linked topic from a Falls short row", () => {
    h.detail.mockReturnValue({ data: detail({ cross_lens }) });
    mount();
    const card = screen.getByRole("region", { name: "Breakdown" });
    fireEvent.click(
      within(card).getByRole("button", {
        name: /Said it was done but the tool failed/,
      }),
    );
    expect(pathname()).toBe("/dashboard/insights/p1/topics/short/s1");
  });

  it("names the Few errors chip from what users did", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { chips: ["silent_failure"], silent_failure: true },
        signals,
        story: "silent",
      }),
    });
    mount();
    expect(silentTip(signals, "sessions")).toBe(
      "Few or no errors in Error Feed, but 16% of users asked again",
    );
    expect(screen.getByText("Few errors")).toBeVisible();
    expect(didTip("sessions", true)).toBe(
      "Read from behaviour in every session. Nobody was asked. Red = 5 points or more above the project average. Silent failure: few or no errors were logged, so mostly behaviour shows this problem.",
    );
  });

  // A Topics row's Few errors chip says the same, from the list's read.
  it("names a row's Few errors chip from the signal the list names", () => {
    const silent = { signal: "reasked", rate: 0.38, project_rate: 0.1 };
    expect(silentChipTip(silent, "sessions")).toBe(
      "Few or no errors in Error Feed, but 38% of users asked again",
    );
    expect(silentChipTip({ ...silent, signal: "left_mid" }, "calls")).toBe(
      "Few or no errors in Error Feed, but 38% of calls left mid-conversation",
    );
    expect(silentChipTip(null)).toBeUndefined();
  });

  it("opens a silent failure's breakdown on what users did", () => {
    h.detail.mockReturnValue({
      data: detail({ concentration, signals, story: "silent" }),
    });
    mount();
    const card = screen.getByRole("region", { name: "Breakdown" });
    expect(
      within(card).getByRole("button", { name: "What users did" }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(within(card).getByText("Re-asked")).toBeVisible();
  });

  it("shows no breakdown when the server breaks the topic down no way", () => {
    mount();
    expect(screen.queryByRole("region", { name: "Breakdown" })).toBeNull();
  });
});

describe("live topic conversations", () => {
  it("shows the server's examples as cards, read once without refreshing", () => {
    h.examples = EXAMPLES;
    mount();
    expect(h.sessions).toHaveBeenCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ ...range, kind: "examples", refetch: false }),
    );
    const section = screen.getByRole("region", { name: "Conversations" });
    expect(within(section).getByText("Unresolved")).toBeVisible();
    expect(within(section).getByText("Resolved")).toBeVisible();
    expect(within(section).getByText("Where is my refund?")).toBeVisible();
    // Two that no model read: the user's words and the agent's last ones,
    // with nothing marked in them.
    expect(within(section).getByText("Your refund was issued.")).toBeVisible();
    expect(within(section).getByText("Refund confirmed")).toBeVisible();
    expect(
      within(section).getByText("It reached your card on Monday."),
    ).toBeVisible();
    expect(section.querySelector(".q")).toBeNull();
    expect(
      within(section).getByRole("button", { name: "All 12.5k" }),
    ).toBeVisible();
  });

  // The page is drawn again when the address changes, for seconds on a large
  // topic: nothing showed until then.
  it("shows a conversation at once, and names it in the address after", async () => {
    h.examples = EXAMPLES;
    mount();
    const section = screen.getByRole("region", { name: "Conversations" });
    fireEvent.click(within(section).getByText("Where is my refund?"));
    expect(conversation()).toHaveAttribute("data-id", "u1");
    expect(search().has("example")).toBe(false);
    await waitFor(() => expect(search().get("example")).toBe("u1"));
    expect(conversation()).toHaveAttribute("data-id", "u1");
    pressIn("Close");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(search().has("example")).toBe(false);
  });

  it("stays closed when it is closed before the address names it", async () => {
    h.examples = EXAMPLES;
    mount();
    const section = screen.getByRole("region", { name: "Conversations" });
    fireEvent.click(within(section).getByText("Where is my refund?"));
    pressIn("Close");
    expect(screen.queryByRole("dialog")).toBeNull();
    await act(() => new Promise((resolve) => setTimeout(resolve, 400)));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(search().has("example")).toBe(false);
  });

  // On a phone the drawer covers the page, and Back is how one closes it.
  it("closes a conversation with Back, and leaves no step behind on closing", async () => {
    // The page of the test before gives its focus back a moment later.
    await act(() => new Promise((resolve) => setTimeout(resolve)));
    h.examples = EXAMPLES;
    h.walk.mockImplementation(walkOf(["u1", "u2"]));
    mount();
    const open = () => search().get("example");
    const card = () =>
      within(
        screen.getByRole("region", { name: "Conversations", hidden: true }),
      ).getByText("Where is my refund?");
    fireEvent.click(card());
    pressIn("Next");
    await waitFor(() => expect(open()).toBe("u2"));
    act(() => goBy(-1));
    expect(open()).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    // The conversation last read has the focus.
    await waitFor(() =>
      expect(document.activeElement).toHaveAttribute("data-conversation", "u2"),
    );
    act(() => goBy(1));
    expect(open()).toBe("u2");
    pressIn("Close");
    expect(open()).toBeNull();
    // Closing took the same step back: Forward opens it again.
    act(() => goBy(1));
    expect(open()).toBe("u2");
  });

  it("closes a conversation its own link opened without leaving the page", () => {
    mount({ example: "u1" });
    const page = pathname();
    pressIn("Close");
    expect(search().has("example")).toBe(false);
    expect(pathname()).toBe(page);
  });

  it("moves a conversation out with the ×, into no topic, until Undo", async () => {
    h.examples = EXAMPLES;
    mount();
    const section = screen.getByRole("region", { name: "Conversations" });
    const [remove] = within(section).getAllByRole("button", {
      name: "Remove from topic",
    });
    fireEvent.click(remove);
    await waitFor(() => expect(h.edit).toHaveBeenCalled());
    const [body] = h.edit.mock.calls[0];
    expect(body).toEqual({
      project_id: "p1",
      lens: "want",
      op: "move_session",
      unit_ids: ["u1"],
    });
    expect(body).not.toHaveProperty("into");
    const moved = await within(section).findByTestId("topic-card-moved");
    expect(within(moved).getByText("Removed")).toBeVisible();
    expect(within(section).queryByText("Where is my refund?")).toBeNull();
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Removed from Refund status. Future sorting learns from this.",
      expect.objectContaining({ variant: "success", autoHideDuration: 20000 }),
    );
    fireEvent.click(within(moved).getByRole("button", { name: "Undo" }));
    // It says so until the server answers, and is pressed once.
    const undoing = within(moved).getByRole("button", { name: "Undoing…" });
    expect(undoing).toBeDisabled();
    fireEvent.click(undoing);
    await waitFor(() =>
      expect(h.undo).toHaveBeenCalledWith({
        project_id: "p1",
        lens: "want",
        edit_id: "e1",
      }),
    );
    await waitFor(() =>
      expect(within(section).queryByTestId("topic-card-moved")).toBeNull(),
    );
    expect(within(section).getByText("Where is my refund?")).toBeVisible();
    expect(h.undo).toHaveBeenCalledTimes(1);
  });

  it("offers no × to someone who can't change topics", () => {
    h.canRun = false;
    h.examples = EXAMPLES;
    mount();
    expect(
      screen.queryByRole("button", { name: "Remove from topic" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "More topic actions" }),
    ).toBeNull();
  });

  it("names outcomes in the project's words", () => {
    h.detail.mockReturnValue({
      data: detail({
        unit_label: { one: "run", many: "runs" },
        outcome_labels: {
          resolved: "Completed",
          partial: "Partly",
          escalated: "Returned",
          unresolved: "Failed",
          unclear: "Unclear",
        },
        subtopics: [
          {
            id: "s1",
            name: "Late refund",
            sessions: 40,
            outcomes: {
              resolved: 10,
              partial: 0,
              escalated: 10,
              unresolved: 20,
              unclear: 0,
            },
            measure: { value: 0.25 },
          },
        ],
      }),
    });
    h.examples = {
      total: 1,
      next_cursor: null,
      rows: [
        {
          unit_id: "u1",
          started_at: "2026-11-30T10:00:00+00:00",
          outcome: "escalated",
          chips: [],
          ask: "Cancel my plan",
          broke_reply: "",
          broke_turn: null,
          summary: "",
        },
      ],
    };
    mount();
    const conversations = screen.getByRole("region", { name: "Conversations" });
    expect(
      within(conversations).getByText("Returned").closest(".MuiChip-root"),
    ).not.toBeNull();
    // The subtopic's bar reads its outcomes in the same words.
    expect(
      screen.getByRole("img", { name: /^Completed .*, Returned .*, Failed / }),
    ).toBeInTheDocument();
  });

  it("keeps the paged list, with its two-way switch, behind All N", () => {
    h.examples = EXAMPLES;
    mount();
    // Read only once it opens.
    const reads = h.sessions.mock.calls.map(([, , opts]) => opts);
    const closed = reads.filter((opts) => opts.kind === "all");
    expect(closed.every((opts) => opts.enabled === false)).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "All 12.5k" }));
    const drawer = screen.getByRole("dialog", { name: "All conversations" });
    const all = within(drawer).getByRole("button", { name: "All" });
    const bad = within(drawer).getByRole("button", { name: "Ended badly" });
    expect(all).toHaveAttribute("aria-pressed", "true");
    expect(h.sessions).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ kind: "all", page_size: 20, enabled: true }),
    );
    fireEvent.click(bad);
    expect(bad).toHaveAttribute("aria-pressed", "true");
    expect(all).toHaveAttribute("aria-pressed", "false");
    expect(h.sessions).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ kind: "ended_badly" }),
    );
  });

  // The drawer stays where it was: thirty are read in a row, and Undo stands
  // in the place of the button that was pressed.
  it("moves an open conversation out and keeps it in sight, with Undo", async () => {
    mount({ example: "u1" });
    const drawer = conversation();
    pressIn("Remove");
    expect(
      await within(drawer).findByText("Moved out of Refund status"),
    ).toBeVisible();
    expect(search().get("example")).toBe("u1");
    expect(h.edit).toHaveBeenCalledWith({
      project_id: "p1",
      lens: "want",
      op: "move_session",
      unit_ids: ["u1"],
    });
    expect(within(drawer).queryByRole("button", { name: "Remove" })).toBeNull();
    pressIn("Undo");
    await waitFor(() => expect(h.undo).toHaveBeenCalled());
    expect(
      await within(drawer).findByRole("button", { name: "Remove" }),
    ).toBeVisible();
  });

  it("offers no Remove to someone who can't change topics", () => {
    mount({ example: "u1" });
    // Of this topic alone: a link may have opened one that is in another.
    expect(handed().removal).toMatchObject({ topicId: "t1" });
    cleanup();
    h.canRun = false;
    mount({ example: "u1" });
    expect(handed().removal).toBeNull();
  });

  // What the screen does with a conversation is tested with it, in
  // projects/TracesDrawer; here, what the page hands it.
  it("opens a conversation with what the topic knows of it", () => {
    h.walk.mockImplementation(walkOf(["u1"], BROKE));
    const labels = { unresolved: "Failed" };
    h.detail.mockReturnValue({ data: detail({ outcome_labels: labels }) });
    mount({ example: "u1" });
    expect(handed()).toMatchObject({
      projectId: "p1",
      unit: "session",
      rowData: { session_id: "u1" },
      topic: { id: "t1", name: "Refund status", lens: "want" },
      known: BROKE,
      // The outcomes in the project's own words.
      labels,
      // Every conversation of a topic was read.
      awaitsReading: true,
    });
    expect(handed().at).toBeUndefined();
    // The list it was opened from: the topic's, in the page's time range.
    expect(h.walk).toHaveBeenLastCalledWith(
      expect.objectContaining({
        projectId: "p1",
        topicId: "t1",
        id: "u1",
        range: expect.objectContaining(range),
        only: "",
      }),
    );
  });

  it("opens a run of a project read by runs as a run", () => {
    h.detail.mockReturnValue({
      data: detail({ unit_label: { one: "run", many: "runs" } }),
    });
    mount({ example: "u1" });
    expect(handed()).toMatchObject({
      unit: "run",
      rowData: { session_id: "u1" },
    });
  });

  it("goes through the list of those that ended badly when opened from it", async () => {
    h.examples = EXAMPLES;
    h.sessions.mockImplementation((pid, topicId, opts) =>
      opts?.kind === "examples"
        ? { data: EXAMPLES }
        : { data: { ...EXAMPLES, rows: [EXAMPLES.rows[0]] } },
    );
    mount();
    fireEvent.click(screen.getByRole("button", { name: "All 12.5k" }));
    const all = screen.getByRole("dialog", { name: "All conversations" });
    fireEvent.click(within(all).getByRole("button", { name: "Ended badly" }));
    fireEvent.click(within(all).getByText("Where is my refund?"));
    await waitFor(() => expect(search().get("example")).toBe("u1"));
    expect(h.walk).toHaveBeenLastCalledWith(
      expect.objectContaining({ id: "u1", only: "badly" }),
    );
  });

  it("goes on in the part of the list its address names, until it is closed", async () => {
    h.walk.mockImplementation(walkOf(["u1", "u2"]));
    mount({ example: "u1", only: "unresolved" });
    const part = () => h.walk.mock.calls.at(-1)[0].only;
    expect(part()).toBe("unresolved");
    pressIn("Next");
    await waitFor(() => expect(search().get("example")).toBe("u2"));
    expect(search().get("only")).toBe("unresolved");
    expect(part()).toBe("unresolved");
    // Back or a link to another part counts at once.
    const other = search();
    other.set("only", "badly");
    act(() => goBy({ search: `?${other}` }, { replace: true }));
    expect(part()).toBe("badly");
    pressIn("Close");
    expect(search().has("only")).toBe(false);
  });

  it("goes through every conversation where the address names no part it knows", () => {
    h.walk.mockImplementation(walkOf(["u1", "u2"]));
    mount({ example: "u1", only: "sideways" });
    expect(h.walk).toHaveBeenLastCalledWith(
      expect.objectContaining({ id: "u1", only: "" }),
    );
  });

  // Links sent before traces were named in them hold the turn's number.
  it.each([
    [{ turn: 6 }, { turn: 6 }],
    [{ trace: "tr-6" }, { traceId: "tr-6" }],
  ])(
    "keeps the turn of a link (%o) only for the conversation it names",
    async (named, at) => {
      h.walk.mockImplementation(walkOf(["u1", "u2"]));
      mount({ example: "u1", ...named });
      expect(handed().at).toMatchObject(at);
      pressIn("Next");
      expect(handed().at).toBeUndefined();
      await waitFor(() => expect(search().get("example")).toBe("u2"));
      expect(search().has("turn")).toBe(false);
      expect(search().has("trace")).toBe(false);
    },
  );

  it("shows the next conversation at once, its address when one rests on it", async () => {
    h.walk.mockImplementation(walkOf(["u1", "u2", "u3"]));
    mount({ example: "u1" });
    const seen = [];
    const press = () => {
      pressIn("Next");
      seen.push([handed().rowData.session_id, search().get("example")]);
    };
    press();
    press();
    expect(seen).toEqual([
      ["u2", "u1"],
      ["u3", "u1"],
    ]);
    await waitFor(() => expect(search().get("example")).toBe("u3"));
    // An address that changes by itself opens what it names.
    const other = search();
    other.set("example", "u1");
    act(() => goBy({ search: `?${other}` }, { replace: true }));
    expect(handed().rowData.session_id).toBe("u1");
  });

  // The chart of those that ended badly each day is the page's; the screen
  // keeps the way to the fix plan, with how many there were.
  it("offers the fix plan for one that broke, saying how many ended badly", () => {
    h.walk.mockImplementation(walkOf(["u1"], BROKE));
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          root_cause: { text: "Says done too early.", fix: "Wait for it" },
          outcomes: { resolved: 14, partial: 40, escalated: 2, unresolved: 21 },
        },
      }),
    });
    mount({ example: "u1" });
    expect(
      within(conversation()).getByRole("button", { name: "Fix plan" }),
    ).toHaveAttribute(
      "title",
      "23 sessions of this topic ended badly in this time range. Suggested fix: Wait for it. Opens the 4-step plan on the topic page.",
    );
  });

  it.each([
    [
      "one that did not break",
      { diagnosis: { ...READING, failure_present: false } },
      {},
    ],
    ["one that was not read", { diagnosis: null }, {}],
    ["a topic with no suggested fix", {}, { root_cause: null }],
  ])("offers no fix plan for %s", (_, row, topic) => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { root_cause: { text: "Early.", fix: "Wait." }, ...topic },
      }),
    });
    h.walk.mockImplementation(walkOf(["u1"], { ...BROKE, ...row }));
    mount({ example: "u1" });
    expect(
      within(conversation()).queryByRole("button", { name: "Fix plan" }),
    ).toBeNull();
  });

  // A session's traces the screen itself adds, wherever it opens.
  it("adds a run to a dataset beside it, which stays, and a session not twice", async () => {
    h.walk.mockImplementation(walkOf(["u1"], BROKE));
    mount({ example: "u1" });
    expect(handed().actions).toEqual([]);
    cleanup();
    h.detail.mockReturnValue({
      data: detail({ unit_label: { one: "run", many: "runs" } }),
    });
    mount({ example: "u1" });
    pressIn("Add to dataset");
    const dataset = await screen.findByTestId("dataset");
    expect(JSON.parse(dataset.textContent)).toEqual({
      overlay: true,
      about: "Adds the run “Refund claimed too early”.",
      selectedTraces: ["u1"],
    });
    expect(conversation()).toHaveAttribute("data-id", "u1");
  });

  // The page behind the screen stays alive.
  it("goes through all of them again when a card opens another one", async () => {
    h.examples = EXAMPLES;
    h.sessions.mockImplementation((pid, topicId, opts) =>
      opts?.kind === "examples"
        ? { data: EXAMPLES }
        : { data: { ...EXAMPLES, rows: [EXAMPLES.rows[0]] } },
    );
    mount();
    fireEvent.click(screen.getByRole("button", { name: "All 12.5k" }));
    const all = screen.getByRole("dialog", { name: "All conversations" });
    fireEvent.click(within(all).getByRole("button", { name: "Ended badly" }));
    fireEvent.click(within(all).getByText("Where is my refund?"));
    expect(h.walk).toHaveBeenLastCalledWith(
      expect.objectContaining({ id: "u1", only: "badly" }),
    );
    await waitFor(() => expect(search().get("only")).toBe("badly"));
    const cards = screen.getByRole("region", {
      name: "Conversations",
      hidden: true,
    });
    fireEvent.click(within(cards).getByText("Refund confirmed"));
    expect(h.walk).toHaveBeenLastCalledWith(
      expect.objectContaining({ id: "u2", only: "" }),
    );
    expect(search().has("only")).toBe(false);
  });

  it("goes to the fix plan from the transcript once the drawer has closed", async () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { root_cause: { text: "Says done too early.", fix: "Wait." } },
      }),
    });
    h.walk.mockImplementation(walkOf(["u1"], BROKE));
    const plan = document.createElement("section");
    plan.id = "fix-plan";
    plan.scrollIntoView = vi.fn();
    document.body.appendChild(plan);
    try {
      mount({ example: "u1" });
      pressIn("Fix plan");
      // Not at the click: the closing drawer would give focus back first.
      expect(plan.scrollIntoView).not.toHaveBeenCalled();
      expect(search().has("example")).toBe(false);
      await waitFor(() => expect(plan.scrollIntoView).toHaveBeenCalled());
    } finally {
      plan.remove();
    }
  });

  it("opens every conversation in Sessions with the topic as its filter", () => {
    const TID = "8f3a51c2-0000-4000-8000-000000000001";
    h.examples = EXAMPLES;
    h.detail.mockReturnValue({ data: detail({ topic: { id: TID } }) });
    mount({ topicId: TID });
    const all = screen.getByRole("link", { name: "All 12.5k" });
    const url = new URL(all.getAttribute("href"), "https://x.invalid");
    expect(url.pathname).toBe("/dashboard/observe/p1/sessions");
    expect(url.searchParams.get("topic")).toBe(`want:${TID}`);
    expect(url.searchParams.get("topicName")).toBe("Refund status");
    expect(url.searchParams.get("topicBack")).toContain(
      `/dashboard/insights/p1/topics/want/${TID}`,
    );
    // In the page's period, so the list holds as many as the link says.
    const dates = JSON.parse(url.searchParams.get("sessionDateFilter"));
    expect(dates.dateFilter.map((d) => new Date(d).toISOString())).toEqual([
      range.start,
      range.end,
    ]);
  });

  // Partly was a mint close to white here, and another green than the list's.
  it("draws a sub-topic's outcomes in the Topics list's colours", () => {
    const sub = (id, name, worse) => ({
      id,
      name,
      sessions: 40,
      outcomes: { resolved: 20, partial: 20 },
      measure: { value: 0.5 },
      worse,
    });
    h.detail.mockReturnValue({
      data: detail({
        subtopics: [sub("a", "Late refund", true), sub("b", "Quick one")],
      }),
    });
    mount();
    const card = screen.getByRole("region", { name: "Sub-topics" });
    const bars = within(card).getAllByLabelText(/^Resolved 50%/);
    expect(bars.map((bar) => bar.getAttribute("data-tone"))).toEqual([
      null,
      "calm",
    ]);
    const green = palette("light").status.success.solid;
    expect(bars[0].children[1]).toHaveStyle({
      backgroundColor: alpha(green, 0.24),
    });
  });

  // Three sub-topics held 63 of a topic's 90 sessions, and nothing said so.
  it("says how many of the topic's sessions are in no sub-topic", () => {
    const sub = (id, sessions) => ({
      id,
      name: id,
      sessions,
      outcomes: { resolved: sessions },
      measure: { value: 1 },
      worse: false,
    });
    const card = (sessions, extra = {}) => {
      cleanup();
      h.detail.mockReturnValue({
        data: detail({
          topic: { sessions },
          subtopics: [sub("a", 33), sub("b", 16), sub("c", 14)],
          ...extra,
        }),
      });
      mount();
      return screen.getByRole("region", { name: "Sub-topics" });
    };
    expect(card(90)).toHaveTextContent("27 sessions are in none of them");
    const runs = { unit_label: { one: "run", many: "runs" } };
    expect(card(64, runs)).toHaveTextContent("1 run is in none of them");
    expect(card(63)).not.toHaveTextContent("in none of them");
  });

  it("opens a sub-topic's sessions as Topic › sub-topic, red when worse", () => {
    const TID = "8f3a51c2-0000-4000-8000-000000000001";
    const SID = "8f3a51c2-0000-4000-8000-000000000002";
    h.detail.mockReturnValue({
      data: detail({
        topic: { id: TID },
        subtopics: [
          {
            id: SID,
            name: "Late refund",
            sessions: 400,
            outcomes: { resolved: 100, unresolved: 300 },
            measure: { value: 0.25 },
            worse: true,
          },
        ],
      }),
    });
    mount({ topicId: TID });
    const card = screen.getByRole("region", { name: "Sub-topics" });
    const row = within(card).getByRole("link", { name: /Late refund/ });
    expect(row).toHaveAttribute("data-worse", "true");
    const url = new URL(row.getAttribute("href"), "https://x.invalid");
    expect(url.searchParams.get("topic")).toBe(`want:${SID}`);
    expect(url.searchParams.get("topicName")).toBe(
      "Refund status › Late refund",
    );
  });
});

describe("live topic scope controls", () => {
  it("shows the window as a time range and moves it", () => {
    clockAt(range.end);
    mount();
    fireEvent.click(
      screen.getByRole("button", { name: "Time range: Past 14D" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Past 30D" }));
    const next = search();
    expect(Date.parse(next.get("end")) - Date.parse(next.get("start"))).toBe(
      30 * DAY,
    );
    expect(h.detail).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.objectContaining({
        start: next.get("start"),
        end: next.get("end"),
      }),
    );
  });

  it("ends a new window on the next whole hour, so a repeat read is the server's copy", () => {
    clockAt("2026-12-17T10:20:31.250Z");
    mount();
    // Two weeks that ended on Dec 2 are not the past 14 days any more.
    fireEvent.click(
      screen.getByRole("button", { name: "Time range: Nov 18 – Dec 1" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Past 7D" }));
    const next = search();
    expect(next.get("end")).toBe("2026-12-17T11:00:00.000Z");
    expect(next.get("start")).toBe("2026-12-10T11:00:00.000Z");
  });

  it("drops the list's goal when the window moves, as it was set for the old one", () => {
    clockAt(range.end);
    mount({ goal: 0.9 });
    expect(h.plan.mock.calls.at(-1)[0].goal).toBe(0.9);
    fireEvent.click(
      screen.getByRole("button", { name: "Time range: Past 14D" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Past 24h" }));
    expect(search().has("goal")).toBe(false);
    expect(h.plan.mock.calls.at(-1)[0].goal).toBeNull();
  });

  it("drops the list's goal when new filters apply", () => {
    mount({ goal: 0.9 });
    const props = h.filter.mock.calls.at(-1)[0];
    act(() => props.onApply([{ ...panelRow }]));
    expect(search().has("goal")).toBe(false);
    expect(h.plan.mock.calls.at(-1)[0].goal).toBeNull();
  });

  it("reads the server's goal for this window before the list's", () => {
    h.detail.mockReturnValue({ data: detail({ goal: 0.85 }) });
    mount({ goal: 0.9 });
    expect(h.plan.mock.calls.at(-1)[0].goal).toBe(0.85);
  });

  it("hands Close the loop the goal's reason, the errors, the route and a silent failure", () => {
    const route = {
      model: "gpt-5.1-mini",
      cost: 0.12,
      routed_cost: 0.05,
      saving: 0.58,
    };
    h.detail.mockReturnValue({
      data: detail({
        goal: 0.85,
        goal_why: "the 92% of the previous 7 days",
        errors: 14,
        route,
        story: "silent",
      }),
    });
    mount({ goal: 0.9 });
    const props = h.plan.mock.calls.at(-1)[0];
    expect(props.goalWhy).toBe("the 92% of the previous 7 days");
    expect(props.errors).toBe(14);
    expect(props.route).toEqual(route);
    expect(props.silent).toBe(true);
    expect(props.units).toEqual({ one: "session", many: "sessions" });
  });

  it("gives the list's goal no reason, as the server's reason is for its own", () => {
    h.detail.mockReturnValue({
      data: detail({ goal_why: "the average across all sessions: 70%" }),
    });
    mount({ goal: 0.9 });
    const props = h.plan.mock.calls.at(-1)[0];
    expect(props.goal).toBe(0.9);
    expect(props.goalWhy).toBeNull();
  });

  it("names the header's plan Cut the cost on a topic with a cheaper route", () => {
    h.detail.mockReturnValue({
      data: detail({
        route: { model: "m", cost: 0.1, routed_cost: 0.05, saving: 0.5 },
      }),
    });
    mount();
    expect(screen.getByRole("button", { name: "Cut the cost" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Fix plan" })).toBeNull();
  });

  it("keeps the server's goal when the window moves", () => {
    clockAt(range.end);
    h.detail.mockReturnValue({ data: detail({ goal: 0.85 }) });
    mount({ goal: 0.9 });
    fireEvent.click(
      screen.getByRole("button", { name: "Time range: Past 14D" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Past 24h" }));
    expect(search().has("goal")).toBe(false);
    expect(h.plan.mock.calls.at(-1)[0].goal).toBe(0.85);
  });

  it("names a window that matches no preset by its dates", () => {
    mount({ start: "2026-11-20T00:00:00.000Z" });
    // It ends as Dec 2 begins, so Dec 1 is its last day.
    expect(
      screen.getByRole("button", { name: "Time range: Nov 20 – Dec 1" }),
    ).toBeVisible();
    // The way back keeps those dates: it opened Past 7D before.
    const crumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    const back = within(crumb).getByRole("link", { name: "Topics" });
    const to = new URL(back.getAttribute("href"), "https://x.invalid");
    expect(to.searchParams.get("start")).toBe("2026-11-20T00:00:00.000Z");
    expect(to.searchParams.get("end")).toBe(range.end);
    expect(to.searchParams.has("days")).toBe(false);
  });

  it("keeps its preset, and the way back to it, on a page left open past the hour", () => {
    clockAt("2026-12-02T01:05:00.000Z");
    mount();
    expect(
      screen.getByRole("button", { name: "Time range: Past 14D" }),
    ).toBeVisible();
    const crumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    const back = within(crumb).getByRole("link", { name: "Topics" });
    const to = new URL(back.getAttribute("href"), "https://x.invalid");
    expect(to.searchParams.get("days")).toBe("14");
    expect(to.searchParams.has("start")).toBe(false);
  });

  it("goes back by its dates from two weeks that ended since", () => {
    clockAt("2026-12-28T10:00:00.000Z");
    mount();
    const crumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    const back = within(crumb).getByRole("link", { name: "Topics" });
    const to = new URL(back.getAttribute("href"), "https://x.invalid");
    expect(to.searchParams.get("start")).toBe(range.start);
    expect(to.searchParams.get("end")).toBe(range.end);
    expect(to.searchParams.has("days")).toBe(false);
  });

  it("applies new filters as an opaque selection", () => {
    mount();
    const props = h.filter.mock.calls.at(-1)[0];
    expect(props.rows).toEqual([]);
    expect(props.unit).toBe("sessions");
    act(() => props.onApply([{ ...panelRow }]));
    const next = search();
    expect(next.get("cohort")).toMatch(/^[a-f0-9]{32}$/);
    expect(screen.getByTestId("where").textContent).not.toContain(
      "private-filter",
    );
    expect(h.detail).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.objectContaining({
        cohort: next.get("cohort"),
        filters: [expect.objectContaining({ column_id: "tenant" })],
      }),
    );
    expect(screen.getByText("1 active filter")).toBeVisible();
    // The filter control stays mounted across the apply and shows the rows.
    expect(h.filterMounts).toBe(1);
    expect(h.filter.mock.calls.at(-1)[0].rows).toHaveLength(1);
    // With filters on, the saved whole-topic explanation still opens, as
    // the design's Why entry points do under a filter, and its tooltip says
    // it covers every session and the filters are not applied there.
    const why = screen.getByRole("link", { name: "Why it dropped" });
    expect(why.getAttribute("href")).toBe(
      "/dashboard/insights/p1/reports/why/e1",
    );
    expect(why.getAttribute("title")).toMatch(
      /^Without the filter: .+\. Opens the explanation for all sessions\. Your filters are not applied there\.$/,
    );
    expect(
      screen.queryByRole("button", { name: "Explain this change" }),
    ).toBeNull();
  });

  it("keeps the scope controls while the topic loads", () => {
    clockAt(range.end);
    h.detail.mockReturnValue({ isLoading: true });
    mount();
    expect(
      screen.getByRole("button", { name: "Time range: Past 14D" }),
    ).toBeVisible();
    expect(h.filter).toHaveBeenCalled();
  });

  it("clears the selection when the filters are removed", () => {
    const store = createLiveCohorts("p1", "ws");
    const id = store.save([{ ...panelRow }]);
    mount({ store, cohort: id });
    const props = h.filter.mock.calls.at(-1)[0];
    expect(props.rows).toHaveLength(1);
    act(() => props.onApply([]));
    expect(search().has("cohort")).toBe(false);
    expect(h.detail).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.not.objectContaining({ cohort: expect.anything() }),
    );
  });

  it("counts what the filters keep in the panel's footer, as the list does", () => {
    h.live.mockImplementation((kind, params) =>
      kind === "overview" && params.filters?.length
        ? { data: { totals: { sessions: 8410, matched_sessions: 752 } } }
        : { data: { topics: LENS_TOPICS } },
    );
    const store = createLiveCohorts("p1", "ws");
    const id = store.save([{ ...panelRow }]);
    mount({ store, cohort: id, client: new QueryClient() });
    expect(h.live).toHaveBeenCalledWith(
      "overview",
      expect.objectContaining({
        project_id: "p1",
        lens: "want",
        filters: [expect.objectContaining({ column_id: "tenant" })],
      }),
      true,
    );
    expect(h.filter.mock.calls.at(-1)[0].matchCount).toEqual({
      matched: 752,
      total: 8410,
      many: "sessions",
    });
  });

  it("says it is counting while that read runs, and nothing with no filters", () => {
    h.live.mockImplementation((kind, params) =>
      kind === "overview" && params.filters?.length
        ? { isLoading: true }
        : { data: { topics: LENS_TOPICS } },
    );
    const store = createLiveCohorts("p1", "ws");
    const id = store.save([{ ...panelRow }]);
    mount({ store, cohort: id, client: new QueryClient() });
    expect(h.filter.mock.calls.at(-1)[0].matchCount).toEqual({
      pending: true,
    });
    act(() => h.filter.mock.calls.at(-1)[0].onApply([]));
    expect(h.filter.mock.calls.at(-1)[0].matchCount).toBeNull();
  });

  it("reads no count where the page has no query client", () => {
    const store = createLiveCohorts("p1", "ws");
    const id = store.save([{ ...panelRow }]);
    mount({ store, cohort: id, client: null });
    expect(h.live).not.toHaveBeenCalledWith(
      "overview",
      expect.objectContaining({ filters: expect.anything() }),
      true,
    );
    expect(h.filter.mock.calls.at(-1)[0].matchCount).toBeNull();
  });
});

describe("live topic why it happens", () => {
  const CAUSE = {
    text: "The agent says a refund is done before the tool confirms it.",
    evidence: [
      { quote: "It is done.", unit_id: "u1" },
      { quote: "Your refund was issued.", unit_id: "u2" },
      { quote: "A third quote is left out.", unit_id: "u3" },
    ],
    fix: "Wait for the refund tool before saying it is done.",
  };

  it("leads with the saved explanation, then two quotes and the fix", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          why: {
            explanation_id: "e1",
            clickable: true,
            cause: "Prompt v2.4 changed the refund reply",
          },
          root_cause: CAUSE,
        },
      }),
    });
    mount();
    const why = screen.getByRole("region", { name: "Why it happens" });
    expect(within(why).getByTestId("why-lead")).toHaveTextContent(
      "Prompt v2.4 changed the refund reply",
    );
    expect(within(why).getByRole("link", { name: "See why" })).toBeVisible();
    expect(within(why).getAllByTestId("why-quote")).toHaveLength(2);
    expect(within(why).getByText(/Wait for the refund tool/)).toBeVisible();
    fireEvent.click(
      within(why).getByRole("button", {
        name: "Open the conversation quoted as #2",
      }),
    );
    expect(conversation()).toHaveAttribute("data-id", "u2");
  });

  it("gives the focus back to the quote a conversation was opened from", async () => {
    // The page of the test before gives its focus back a moment later.
    await act(() => new Promise((resolve) => setTimeout(resolve)));
    h.examples = EXAMPLES;
    h.walk.mockImplementation(walkOf(["u2", "u1"]));
    h.detail.mockReturnValue({
      data: detail({ topic: { root_cause: CAUSE } }),
    });
    mount();
    const quote = () =>
      screen.getByRole("button", {
        name: "Open the conversation quoted as #2",
        hidden: true,
      });
    const close = () => {
      // The screen holds the focus while it is there.
      const button = within(conversation()).getByRole("button", {
        name: "Close",
      });
      button.focus();
      fireEvent.click(button);
    };
    quote().focus();
    fireEvent.click(quote());
    close();
    // Also where the page has a card for the same conversation.
    await waitFor(() => expect(quote()).toHaveFocus());
    fireEvent.click(quote());
    pressIn("Next");
    await waitFor(() => expect(search().get("example")).toBe("u1"));
    close();
    // Whoever went on to another one is at that one's card.
    await waitFor(() =>
      expect(document.activeElement).toHaveAttribute("data-conversation", "u1"),
    );
  });

  it("says how sure once: 'Likely cause: Prompt v2.4', not '· Likely'", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          why: {
            explanation_id: "e1",
            clickable: true,
            cause: "Prompt v2.4",
            confidence: "likely",
          },
          root_cause: CAUSE,
        },
      }),
    });
    mount();
    const why = screen.getByRole("region", { name: "Why it happens" });
    expect(within(why).getByTestId("why-lead")).toHaveTextContent(
      /^Likely cause: Prompt v2\.4$/,
    );
  });

  it("states the reported cause when no explanation is saved", () => {
    h.whyOn = false;
    h.detail.mockReturnValue({
      data: detail({ topic: { root_cause: CAUSE } }),
    });
    mount();
    const why = screen.getByRole("region", { name: "Why it happens" });
    expect(within(why).getByTestId("why-lead")).toHaveTextContent(CAUSE.text);
    expect(within(why).queryByRole("link", { name: "See why" })).toBeNull();
  });
});

describe("live topic hand-offs from the Topics tab", () => {
  it("opens the Explore fold at the evals view from ?action=evals", () => {
    mount({ action: "evals" });
    expect(h.fold).toHaveBeenLastCalledWith(
      expect.objectContaining({ focus: "evals" }),
    );
    // Kept once, then taken off the address.
    expect(search().has("action")).toBe(false);
  });

  it("keeps the Explore fold shut on a plain visit", () => {
    mount();
    expect(h.fold).toHaveBeenLastCalledWith(
      expect.objectContaining({ focus: null }),
    );
  });

  it("opens a What moved step's sub-topic in Sessions, another topic's page", () => {
    const TID = "8f3a51c2-0000-4000-8000-000000000001";
    const SID = "8f3a51c2-0000-4000-8000-000000000002";
    h.detail.mockReturnValue({
      data: detail({
        topic: { id: TID },
        subtopics: [{ id: SID, name: "Late refund", sessions: 400 }],
      }),
    });
    mount({ topicId: TID });
    const { onOpenTopic } = h.fold.mock.calls.at(-1)[0];
    act(() => onOpenTopic({ topic_id: SID, name: "Late refund" }));
    expect(pathname()).toBe("/dashboard/observe/p1/sessions");
    expect(search().get("topicName")).toBe("Refund status › Late refund");
  });

  it("opens the ⋯ menu on its changes from ?action=edit", async () => {
    mount({ action: "edit" });
    expect(
      await screen.findByRole("menuitem", { name: "Rename" }),
    ).toBeVisible();
    expect(search().has("action")).toBe(false);
  });
});
