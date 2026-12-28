import React from "react";
import {
  act,
  cleanup,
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
  useParams,
} from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { paths } from "src/routes/paths";
import { roomAtEnd } from "src/sections/common/ux/__tests__/roomAtEnd";

const state = vi.hoisted(() => ({
  query: null,
  apex: [],
  fetches: 0,
  deployment: { isCloud: false },
  promptVersion: { data: undefined, isPending: true, isError: false },
  promptVersionIds: [],
  releases: [],
  releaseCalls: [],
  recent: { events: null, range: null },
  // A flag answer to use instead of the real one, e.g. still pending.
  flag: null,
  // Topics' reads: the project's settings, and a lens's measures and topics.
  topicsConfig: { data: undefined, isLoading: false },
  liveReads: [],
  liveAnswers: {},
}));

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    state.apex.push(props);
    return <div data-testid="apex" />;
  },
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => state.deployment,
}));
vi.mock("src/utils/copyToClipboard", () => ({
  copyToClipboard: vi.fn(async () => true),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("../whyExplainerFlag", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useWhyExplainerFlag: () => state.flag ?? actual.useWhyExplainerFlag(),
  };
});
vi.mock("../whyApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useWhyExplanation: (id, { enabled }) => {
    if (enabled) state.fetches += 1;
    return state.query;
  },
  usePromptVersion: (versionId) => {
    state.promptVersionIds.push(versionId);
    return state.promptVersion;
  },
  markExpected: vi.fn(),
  saveExplanation: vi.fn(),
  guardNextVersion: vi.fn(),
}));
// Mark as expected reports through the app's snackbar module.
vi.mock("src/components/snackbar", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("../releaseMarkers", async (importOriginal) => ({
  ...(await importOriginal()),
  useReleaseMarkers: (projectId, window, options) => {
    state.releaseCalls.push({ projectId, window, options });
    return state.releases;
  },
}));
// The project's two weeks of changes for "All changes (N)", which the
// chart reads once an answer shows: none unless a test gives some, so no
// request leaves the test and the chart lists the run's own changes
// (ChangeMarkers' tests cover the two weeks).
vi.mock("../whatChanged", async (importOriginal) => ({
  ...(await importOriginal()),
  useRecentChanges: () => state.recent,
}));
vi.mock(
  "src/sections/topics/explore/api/configApi",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useTopicsConfig: (projectId) => (projectId ? state.topicsConfig : {}),
  }),
);
// The changes summary the hub's badge reads, whose model switches the chart
// marks: none here, so no request leaves the test.
vi.mock("../whyEntry", async (importOriginal) => ({
  ...(await importOriginal()),
  useChangesSummary: () => ({ summary: null }),
}));
vi.mock("src/sections/topics/explore/live/liveApi", () => ({
  readLiveTopics: vi.fn(),
  useLiveRead: (kind, params, enabled) => {
    state.liveReads.push({ kind, params, enabled });
    return state.liveAnswers[kind] ?? { isPending: true };
  },
}));

import axios from "src/utils/axios";
import { enqueueSnackbar } from "notistack";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { enqueueSnackbar as enqueueAppSnackbar } from "src/components/snackbar";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import {
  countWords,
  guardNextVersion,
  markExpected,
  saveExplanation,
} from "../whyApi";
import {
  CONFIDENCE_MEANING,
  METHOD_STEPS,
  METHOD_TITLE,
} from "../MethodPopover";
import { plotBox } from "../ForkChart";
import WhyPage from "../WhyPage";
import {
  AGENT_AFTER_EVENT,
  AGENT_AFTER_SOURCE,
  ALL_STATES_SOURCES,
  BASELINE_SOURCE,
  EVEN_SPLIT,
  PROMPT_EVENT,
  breakdownExplanation,
  comparedExplanation,
  explanation,
  rampDay,
  scopedExplanation,
  serviceSplit,
} from "./whyFixtures";
import { behaviour } from "./whyBehaviourFixtures";

const theme = createTheme({ palette: palette("light") });
const URL = paths.dashboard.insightsHub.why("p1", "e1");

const loaded = (data) => ({
  data,
  error: null,
  isError: false,
  isPending: false,
  refetch: vi.fn(),
});

const failed = (statusCode, data = undefined) => ({
  data,
  error: { statusCode },
  isError: true,
  isPending: false,
  refetch: vi.fn(),
});

// The release drawer refreshes the release lists through the query client.
const queryClient = new QueryClient();

// A prompt's page in Prompts, naming the template it opened.
function TemplatePage() {
  const { id } = useParams();
  return <div>{`prompt template ${id}`}</div>;
}

// Where the page and its links lead.
function PageRoutes() {
  return (
    <Routes>
      <Route
        path="/dashboard/insights/:observeId/reports/why/:explanationId"
        element={<WhyPage />}
      />
      <Route path="/404" element={<div>not found page</div>} />
      {/* Where the crumb and the verdict's link lead. */}
      <Route
        path="/dashboard/insights/:observeId/ask"
        element={<div>ask tab page</div>}
      />
      <Route
        path="/dashboard/insights/:observeId/reports/why"
        element={<div>changes page</div>}
      />
      <Route
        path="/dashboard/insights/:observeId/topics"
        element={<div>topics overview</div>}
      />
      <Route path="/dashboard/workbench" element={<div>prompts list</div>} />
      <Route
        path="/dashboard/workbench/create/:id"
        element={<TemplatePage />}
      />
    </Routes>
  );
}

// `url` is a path, or `{ pathname, state }` for a page opened with state.
// `role`, when given, is the signed-in person's workspace role.
function pageTree(url = URL, { role = null } = {}) {
  const page = (
    <MemoryRouter initialEntries={[url]}>
      <PageRoutes />
    </MemoryRouter>
  );
  return (
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={theme}>
        {role ? (
          <AuthContext.Provider value={{ authenticated: true, role }}>
            {page}
          </AuthContext.Provider>
        ) : (
          page
        )}
      </ThemeProvider>
    </QueryClientProvider>
  );
}
const renderPage = (url = URL, options = {}) => render(pageTree(url, options));

// Words in an element as the budget counts them, text node by text node, so
// words in sibling elements are not run together.
function wordsIn(element) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  let words = 0;
  while (walker.nextNode()) words += countWords(walker.currentNode.textContent);
  return words;
}

const strip = () => screen.getByRole("list", { name: "Sources checked" });
const chipOf = (lane) =>
  within(strip())
    .getAllByRole("button")
    .find((chip) => chip.getAttribute("data-lane") === lane);
const chipOrder = () =>
  within(strip())
    .getAllByRole("button")
    .map((chip) => chip.getAttribute("data-lane"));
const groups = () =>
  [...strip().children].filter((child) => child.hasAttribute("data-state"));
const groupOrder = () =>
  groups().map((group) => group.getAttribute("data-state"));

// The headline's ⓘ, opened from its button.
async function howWeKnow() {
  fireEvent.mouseOver(screen.getByRole("button", { name: "How we know" }));
  return screen.findByRole("tooltip");
}

beforeEach(() => {
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
  state.query = loaded(explanation());
  state.apex = [];
  state.fetches = 0;
  state.deployment = { isCloud: false };
  // Prompts has not answered yet.
  state.promptVersion = { data: undefined, isPending: true, isError: false };
  state.promptVersionIds = [];
  state.releases = [];
  state.releaseCalls = [];
  state.recent = { events: null, range: null };
  state.flag = null;
  state.topicsConfig = { data: undefined, isLoading: false };
  state.liveReads = [];
  state.liveAnswers = {};
  vi.mocked(trackEvent).mockClear();
  vi.mocked(copyToClipboard).mockClear().mockResolvedValue(true);
  vi.mocked(enqueueSnackbar).mockClear();
  vi.mocked(markExpected).mockReset();
  vi.mocked(saveExplanation).mockReset();
  vi.mocked(enqueueAppSnackbar).mockClear();
});

afterEach(() => {
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

it("ends above the chat button, so that Open fix plan can be reached", () => {
  renderPage();
  // The button's top is 124 px above the bottom.
  expect(roomAtEnd(strip())).toBeGreaterThanOrEqual(124);
});

describe("The Checked strip", () => {
  it("shows eight chips with the states from the snapshot", () => {
    renderPage();
    const chips = within(strip()).getAllByRole("button");
    expect(chips).toHaveLength(8);
    expect(
      Object.fromEntries(
        chips.map((chip) => [
          chip.getAttribute("data-lane"),
          chip.getAttribute("data-state"),
        ]),
      ),
    ).toEqual({
      prompt: "cause",
      model: "not_it",
      agent: "not_connected",
      tool: "not_connected",
      kb: "not_connected",
      gateway: "not_connected",
      eval: "not_connected",
      traffic: "not_connected",
    });
  });

  // The design puts "Connect" on each not-connected chip, with no word in
  // front of the group.
  it("shows a lane with no data source as Connect, never as no change", () => {
    renderPage();
    const group = strip().querySelector('[data-state="not_connected"]');
    expect(within(group).getAllByRole("button")).toHaveLength(6);
    expect(within(group).getAllByTestId("why-connect-word")).toHaveLength(6);
    expect(within(group).queryByTestId("why-group-label")).toBeNull();
    expect(chipOf("kb")).toHaveTextContent("KBConnect");
    expect(chipOf("prompt")).not.toHaveTextContent("Connect");
    expect(
      screen.getByRole("button", {
        name: "KB (Knowledge base), Not connected",
      }),
    ).toBeInTheDocument();
    expect(strip().querySelector('[data-state="no_change"]')).toBeNull();
    // Each not-connected chip carries its own mark.
    expect(
      within(chipOf("gateway")).getByTestId("why-unconnected-mark"),
    ).toBeInTheDocument();
  });

  // "Connect" sits inside the chip, which is the control that opens the way
  // to connect the lane, so it takes the link colour as the design's does.
  it("writes Connect in the link colour inside each not-connected chip", () => {
    renderPage();
    const word = within(chipOf("gateway")).getByTestId("why-connect-word");
    expect(word).toHaveTextContent("Connect");
    expect(word).toHaveStyle({ color: theme.palette.text.link });
  });

  it("names each chip starting with the word it shows", () => {
    renderPage();
    expect(chipOf("kb")).toHaveTextContent("KB");
    expect(chipOf("kb")).toHaveAccessibleName(
      "KB (Knowledge base), Not connected",
    );
    expect(chipOf("traffic")).toHaveAccessibleName(
      "Traffic (Kinds of requests), Not connected",
    );
    expect(chipOf("prompt")).toHaveAccessibleName("Prompts, Cause");
  });

  it("keeps no-change chips at full opacity, so their text stays readable", () => {
    state.query = loaded(
      explanation({ result: { sources: ALL_STATES_SOURCES, lanes: [] } }),
    );
    renderPage();
    expect(chipOf("gateway").getAttribute("data-state")).toBe("no_change");
    expect(chipOf("gateway")).not.toHaveStyle({ opacity: "0.6" });
  });

  it("colours the cause mark only when the metric has a worse side", () => {
    const { unmount } = renderPage();
    expect(within(chipOf("prompt")).getByTestId("why-cause-mark")).toHaveStyle({
      backgroundColor: theme.palette.status.danger.solid,
    });
    unmount();

    state.query = loaded(
      explanation({
        request: {
          metric: { type: "system_metric", id: "span_count" },
          label: "Spans",
          window: {},
        },
      }),
    );
    renderPage();
    expect(within(chipOf("prompt")).getByTestId("why-cause-mark")).toHaveStyle({
      backgroundColor: theme.palette.text.primary,
    });
  });

  it("shows a lane the snapshot leaves out, or reports unread, as Connect", () => {
    state.query = loaded(
      explanation({
        result: {
          // Model is missing, and KB says "no change" although the run
          // found no data source for it.
          sources: [
            { source: "prompt", state: "cause", word: "Prompt v2.4" },
            { source: "kb", state: "no_change", word: "No change" },
            { source: "tool", state: "something_new", word: "?" },
          ],
        },
      }),
    );
    renderPage();
    const group = strip().querySelector('[data-state="not_connected"]');
    expect(within(group).getAllByRole("button")).toHaveLength(7);
    expect(strip().querySelector('[data-state="no_change"]')).toBeNull();
  });

  it("orders the groups cause, part cause, not it, came after, not checked, no change, connect", () => {
    state.query = loaded(
      explanation({
        result: {
          sources: ALL_STATES_SOURCES,
          confidence: "likely",
          lanes: [],
        },
      }),
    );
    renderPage();
    expect(groupOrder()).toEqual([
      "cause",
      "partly",
      "not_it",
      "after",
      "not_tested",
      "no_change",
      "not_connected",
    ]);
    // Inside a group, lanes keep their order (gateway before traffic).
    expect(chipOrder()).toEqual([
      "model",
      "prompt",
      "tool",
      "eval",
      "kb",
      "gateway",
      "traffic",
      "agent",
    ]);
    const labels = groups().map((group) =>
      group.firstElementChild.getAttribute("role") === "listitem"
        ? null
        : group.firstElementChild.textContent,
    );
    expect(labels).toEqual([
      "Cause",
      "Part cause",
      "Not it",
      "Came after",
      "Not checked",
      null,
      null,
    ]);
  });

  it.each([
    ["today's two lanes", undefined],
    ["every state at once", ALL_STATES_SOURCES],
  ])("keeps the strip within 18 words at rest (%s)", (_label, sources) => {
    if (sources) {
      state.query = loaded(explanation({ result: { sources, lanes: [] } }));
    }
    renderPage();
    expect(wordsIn(strip())).toBeGreaterThan(0);
    expect(wordsIn(strip())).toBeLessThanOrEqual(18);
  });

  it("opens the legend from a button, so the keyboard reaches it", async () => {
    renderPage();
    fireEvent.mouseOver(
      screen.getByRole("button", { name: "What the marks mean" }),
    );
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("Every source, and what we found.");
    // Not-connected sources are in the legend, so it does not claim that
    // every source was read.
    expect(tip).not.toHaveTextContent(/we read/);
    expect(tip).toHaveTextContent("Not connected");
  });
});

describe("The verdict", () => {
  it("leads a run that found no cause with its verdict, not a rollout share", () => {
    const base = explanation().result;
    state.query = loaded(
      explanation({
        result: {
          verdict: { kind: "timing", headline: "Not sure yet" },
          cause_event_id: null,
          comparisons: {},
          waterfall: [],
          // The change history saw the prompt version take most sessions.
          change_journey: {
            transitions: [
              {
                at: "2026-11-24T22:00:00+00:00",
                kind: "regression",
                changes: [
                  {
                    key: "prompt_version",
                    before: { label: "v2.3", n: 9, total: 10 },
                    after: { label: "v2.4", n: 8, total: 10 },
                    from_share: 0,
                    to_share: 0.848,
                  },
                ],
                stable: [],
              },
            ],
          },
          events: base.events,
        },
      }),
    );
    renderPage();
    const headline = screen.getByTestId("why-headline");
    expect(headline).toHaveTextContent(/^Not sure yet · \d changes? fits? by/);
    expect(headline).not.toHaveTextContent("of known values");
    // The strip is at rest under the headline, not behind a toggle.
    expect(strip()).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Attribution checks" }),
    ).toBeNull();
  });

  it("puts how sure only in the headline's ⓘ, not next to the headline", () => {
    renderPage();
    expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent(
      "Prompt v2.4 · explains 97%",
    );
    expect(screen.getByTestId("why-headline")).not.toHaveTextContent("Likely");
    expect(screen.queryByTestId("why-confidence")).toBeNull();
  });

  it("says Likely and why in the ⓘ, even if the snapshot says more", async () => {
    state.query = loaded(
      explanation({
        result: { confidence: "very_likely", confidence_capped_by: [] },
      }),
    );
    renderPage();
    const tip = await howWeKnow();
    expect(
      within(tip).getByText("Likely · 6 sources not connected"),
    ).toBeInTheDocument();
  });

  it("lists only the checks that ran, after the sentence, each with its mark", async () => {
    renderPage();
    const tip = await howWeKnow();
    expect(tip).toHaveTextContent(/caused almost all of the drop/);
    const rows = within(tip).getAllByTestId("why-check-row");
    expect(rows.map((row) => row.textContent)).toEqual([
      "Timing fits · Prompt v2.4 landed just before it moved.",
      "Same-day check · With it 55 vs without 91, same days.",
    ]);
    for (const row of rows) {
      expect(within(row).getByRole("img", { name: "Passed" })).toBeVisible();
    }
    // Replay is not available, so it is not listed.
    expect(tip).not.toHaveTextContent("Replay");
    // How much the run read: the changes over the days the chart draws
    // (its first point, Nov 23, to its last, Nov 26), and those near when
    // it started.
    expect(within(tip).getByTestId("why-checked-footer")).toHaveTextContent(
      /sources? checked · 2 changes in 4 days · 1 near when it started\.$/,
    );
  });

  it("marks a check that has not run with an empty circle, and a failed one with a cross", async () => {
    const base = explanation().result;
    state.query = loaded(
      explanation({
        result: {
          checks: [
            { ...base.checks[0], state: "fail", text: "Nothing landed." },
            {
              id: "same_days",
              label: "Re-scored old sessions",
              state: "not_run",
              text: "Old sessions are not re-scored with the new version yet.",
            },
            base.checks[2],
          ],
        },
      }),
    );
    renderPage();
    const tip = await howWeKnow();
    const [timing, rescored] = within(tip).getAllByTestId("why-check-row");
    expect(within(timing).getByRole("img", { name: "Failed" })).toBeVisible();
    expect(rescored).toHaveTextContent(/^Re-scored old sessions · /);
    expect(
      within(rescored).getByRole("img", { name: "Not run yet" }),
    ).toBeVisible();
  });

  it("says Very likely only when every lane was checked", async () => {
    const connected = ALL_STATES_SOURCES.map((s) =>
      s.state === "not_connected" ? { ...s, state: "no_change" } : s,
    );
    state.query = loaded(
      explanation({
        result: {
          sources: connected,
          lanes: [],
          confidence: "very_likely",
          confidence_capped_by: [],
        },
      }),
    );
    renderPage();
    const tip = await howWeKnow();
    expect(within(tip).getByText("Very likely")).toBeInTheDocument();
  });

  it("says No verdict for a saved snapshot without a headline", () => {
    state.query = loaded(
      explanation({ result: { verdict: { kind: "cause", headline: "" } } }),
    );
    renderPage();
    expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent(
      /^No verdict$/,
    );
  });

  it("reads the cause as the share it explains, with its points in the ⓘ", async () => {
    renderPage();
    const heading = screen.getByRole("heading", { level: 3 });
    expect(heading).toHaveTextContent(/^Prompt v2\.4 · explains 97%$/);
    expect(screen.getByTestId("why-headline")).not.toHaveTextContent(
      "30.2 of 31 points",
    );
    expect(countWords(heading.textContent)).toBeLessThanOrEqual(10);
    const tip = await howWeKnow();
    expect(within(tip).getByTestId("why-points")).toHaveTextContent(
      /^30\.2 of 31 points$/,
    );
  });

  it.each([
    ["agent", "Your agent changed"],
    ["users", "Your users changed"],
    ["measurement", "How it's measured changed"],
    ["noise", "Normal ups and downs"],
  ])("puts no line above the headline for the %s family", (family, word) => {
    state.query = loaded(explanation({ family, result: { family } }));
    renderPage();
    expect(screen.queryByTestId("why-family")).toBeNull();
    const answer = screen.getByRole("region", { name: "The answer" });
    expect(answer).not.toHaveTextContent(word);
    // The headline is the answer's first line.
    expect(answer.firstElementChild).toContainElement(
      screen.getByRole("heading", { level: 3 }),
    );
  });

  it("reads the headline alone for a snapshot without a family", () => {
    state.query = loaded(overlapExplanation());
    renderPage();
    expect(screen.queryByTestId("why-family")).toBeNull();
    expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent(
      /^Can't separate yet: 2 changes landed together$/,
    );
  });

  it("puts the answer's action and the ⋯ menu on the headline's row, and Share on the toolbar", () => {
    state.promptVersion = {
      data: {
        id: "3f1c9a52-0000-4000-8000-000000000024",
        template_version: "v2.4",
        original_template: "9a0b1c2d-0000-4000-8000-000000000007",
      },
      isPending: false,
      isError: false,
    };
    renderPage();
    const answer = screen.getByRole("region", { name: "The answer" });
    const actions = within(answer).getByTestId("why-hero-actions");
    expect(
      within(actions).getByRole("link", { name: "Open prompt" }),
    ).toBeInTheDocument();
    expect(
      within(actions).getByRole("button", { name: "More actions" }),
    ).toBeInTheDocument();
    // Beside the headline and the strip, above the chart.
    expect(
      actions.compareDocumentPosition(
        screen.getByRole("img", { name: /^The number over time/ }),
      ) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(within(answer).queryByRole("button", { name: "Share" })).toBeNull();
    const toolbar = screen.getByTestId("why-scope-scope").parentElement;
    expect(
      within(toolbar).getByRole("button", { name: "Share" }),
    ).toBeInTheDocument();
  });

  it("asks the question as the page's section heading, under the workspace title", () => {
    renderPage();
    expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: "Why did Task completion drop from 92% to 61%?",
      }),
    ).toBeInTheDocument();
    // The chip is the points alone, as the design writes it: "61% ↓31".
    expect(screen.getByTestId("why-delta")).toHaveTextContent(/^61%↓31$/);
    expect(screen.getByRole("link", { name: "What changed" })).toHaveAttribute(
      "href",
      paths.dashboard.insightsHub.whyList("p1"),
    );
  });

  it("reads the title's numbers over the last 7 days when Compare asks", () => {
    renderPage(`${URL}?compare=previous`);
    // Before Nov 23–24 (92, 91) against Nov 25–26 (64, 61): the same
    // answer, the numbers of the two stretches.
    expect(screen.getByTestId("why-delta")).toHaveTextContent(/^63%↓29$/);
    expect(
      screen.getByRole("button", { name: /^Compare Previous 7 days$/ }),
    ).toBeInTheDocument();
  });

  it("says when its numbers are from, and when the change recovered", () => {
    state.query = loaded(
      explanation({
        truth_status: "recovered",
        recovered_at: "2026-12-03T05:00:00+00:00",
      }),
    );
    renderPage();
    expect(screen.getByTestId("why-scope-snapshot")).toHaveTextContent(
      "Numbers as of Dec 2, 00:00 UTC",
    );
    expect(screen.getByTestId("why-scope-recovered")).toHaveTextContent(
      "Recovered on Dec 3",
    );
  });

  it("says nothing about recovery while the change still holds", () => {
    renderPage();
    expect(screen.queryByTestId("why-scope-recovered")).toBeNull();
  });

  it("names the day it started on Compare, and the days either side in its tooltip", async () => {
    renderPage();
    // From the first full day after the change.
    const compare = screen.getByRole("button", {
      name: "Compare When it started: Nov 24",
    });
    expect(compare).toHaveAttribute("data-testid", "why-scope-compare");
    // The days are no longer chips of their own.
    expect(screen.queryByTestId("why-scope-before")).toBeNull();
    expect(screen.queryByTestId("why-scope-after")).toBeNull();
    expect(screen.queryByTestId("why-scope-window")).toBeNull();
    fireEvent.mouseOver(compare);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Changed Nov 24, 22:00 UTC · Before Nov 18–24 · After Nov 25–Dec 1",
    );
  });

  it("keeps an after side whose window ends mid-day on that day", async () => {
    state.query = loaded(
      explanation({
        request: {
          ...explanation().request,
          window: {
            start: "2026-11-18T00:00:00+00:00",
            end: "2026-12-01T12:00:00+00:00",
            bucket: "hour",
          },
        },
      }),
    );
    renderPage();
    fireEvent.mouseOver(screen.getByTestId("why-scope-compare"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "After Nov 25–Dec 1",
    );
  });

  it("names the whole window, its last day not the exclusive end, when nothing moved", () => {
    state.query = loaded(noiseExplanation());
    renderPage();
    expect(screen.getByTestId("why-scope-compare")).toHaveTextContent(
      /^Compare Nov 18–Dec 1$/,
    );
  });

  it("says Normal range when nothing moved and the last point was read against one", () => {
    const quiet = noiseExplanation();
    quiet.result.change = {
      ...quiet.result.change,
      normal_band: { lo: 85, hi: 87, method: "before_change" },
    };
    state.query = loaded(quiet);
    renderPage();
    expect(screen.getByTestId("why-scope-compare")).toHaveTextContent(
      /^Compare Normal range$/,
    );
  });

  it("labels Measure, Scope and Compare in one row, in that order", () => {
    renderPage();
    const measure = screen.getByTestId("why-scope-measure");
    const scope = screen.getByTestId("why-scope-scope");
    const compare = screen.getByTestId("why-scope-compare");
    expect(measure).toHaveTextContent(/^Measure Task completion$/);
    expect(scope).toHaveTextContent(/^Scope Whole project$/);
    expect(compare).toHaveTextContent(/^Compare When it started: Nov 24$/);
    expect(
      measure.compareDocumentPosition(scope) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      scope.compareDocumentPosition(compare) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("writes when the numbers are from as small text, not as a chip", () => {
    renderPage();
    const note = screen.getByTestId("why-scope-snapshot");
    expect(note.closest(".MuiChip-root")).toBeNull();
    expect(note.closest("button")).toBeNull();
  });

  it("shows the level before and after, and both windows, on the delta's hover", async () => {
    renderPage();
    const delta = screen.getByTestId("why-delta");
    // Focusable, so the keyboard reaches the same text.
    expect(delta).toHaveAttribute("tabindex", "0");
    fireEvent.mouseOver(delta);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "92% → 61% · Before Nov 18–24 · After Nov 25–Dec 1",
    );
  });

  it.each([
    [0.0001, 0.0003, "$0.0001", "$0.0004"],
    [0.000049, 0.000002, "$0.000049", "$0.000051"],
  ])(
    "writes a cost of %s that rose by %s apart, in the title and its hover",
    async (before, delta, was, is) => {
      state.query = loaded(
        explanation({
          label: "cost",
          request: {
            ...explanation().request,
            metric: { type: "system_metric", id: "cost" },
            label: "cost",
          },
          result: {
            series: {
              unit: "USD",
              points: [{ t: "2026-11-23T00:00:00+00:00", value: before }],
            },
            change: {
              onset: { t: "2026-11-24T22:00:00+00:00", delta },
              segments: [{ mean: before }],
              is_noise: false,
            },
          },
        }),
      );
      renderPage();
      // Never "rise from $0 to $0": the title and its hover write one pair.
      // The hourly series adds up each hour, and the title says so.
      const title = `Why did cost per hour rise from ${was} to ${is}?`;
      expect(
        screen.getByRole("heading", { level: 2, name: title }),
      ).toBeInTheDocument();
      fireEvent.mouseOver(screen.getByTestId("why-delta"));
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        `${was} → ${is}`,
      );
    },
  );

  it("names the slowest 1 in 20, never p95", () => {
    state.query = loaded(
      explanation({
        label: "p95 latency",
        request: {
          metric: { type: "system_metric", id: "latency_p95" },
          label: "p95 latency",
          window: {},
        },
        result: {
          series: {
            unit: "ms",
            points: [
              { t: "2026-11-23T00:00:00+00:00", value: 900 },
              { t: "2026-11-26T00:00:00+00:00", value: 1300 },
            ],
          },
          change: {
            onset: { t: "2026-11-24T22:00:00+00:00", delta: 400 },
            segments: [{ mean: 900 }],
            is_noise: false,
          },
        },
      }),
    );
    renderPage();
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: "Why did latency (slowest 1 in 20) rise from 900 ms to 1,300 ms?",
      }),
    ).toBeInTheDocument();
    // Named as in the menu.
    expect(screen.getByTestId("why-scope-measure")).toHaveTextContent(
      "Latency (slowest 1 in 20)",
    );
    expect(document.body).not.toHaveTextContent(/\bp95\b/);
  });

  it("scopes an Ask answer's share to its run's answered rows", () => {
    const view = renderPage();
    expect(screen.getByTestId("why-scope-scope")).toHaveTextContent(
      /^Scope Whole project$/,
    );
    view.unmount();
    const ask = {
      type: "ask_answer",
      task_id: "t1",
      config_id: "c1",
      label: "No",
    };
    state.query = loaded(
      explanation({
        metric: ask,
        label: "“No” answers",
        request: {
          ...explanation().request,
          metric: ask,
          label: "“No” answers",
        },
      }),
    );
    renderPage();
    expect(screen.getByTestId("why-scope-scope")).toHaveTextContent(
      /^Scope Ask run's answered rows$/,
    );
  });
});

describe("The number tiles", () => {
  it("shows the chance of noise and the likely range within 10 words", () => {
    renderPage();
    const tiles = screen.getByTestId("why-number-tiles");
    expect(within(tiles).getByText("< 1 in 10,000")).toBeInTheDocument();
    expect(within(tiles).getByText("±2.4 points")).toBeInTheDocument();
    expect(within(tiles).getByText("Chance of noise")).toBeInTheDocument();
    expect(wordsIn(tiles)).toBeLessThanOrEqual(10);
  });

  it("gives each tile an ⓘ with its method", async () => {
    renderPage();
    const tiles = screen.getByTestId("why-number-tiles");
    fireEvent.mouseOver(
      within(tiles).getByRole("button", {
        name: "How we work out the chance of noise",
      }),
    );
    // The method by name, then what the number means.
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Pair test: sessions with and without the change on the same days\./,
    );
    expect(
      within(tiles).getByRole("button", {
        name: "How we work out the likely range",
      }),
    ).toBeInTheDocument();
  });

  it("shows no tiles when the run measured no odds", () => {
    state.query = loaded(explanation({ result: { odds: null } }));
    renderPage();
    expect(screen.queryByTestId("why-number-tiles")).toBeNull();
  });
});

describe("The fork chart", () => {
  it("draws the two levels with faint ranges, and the rollout", () => {
    renderPage();
    const { options, series, type } = state.apex.at(-1);
    expect(type).toBe("rangeArea");
    expect(series.map((s) => s.type)).toEqual([
      "rangeArea",
      "rangeArea",
      "line",
      "line",
      "line",
    ]);
    expect(options.fill.opacity.slice(0, 2)).toEqual([0.08, 0.08]);
    const rollout = options.annotations.xaxis.find((a) => a.x2);
    expect(rollout.label.text).toBe("84% rolled out");
    const legend = screen.getByTestId("why-fork-legend");
    expect(within(legend).getByText("Prompt v2.4")).toBeInTheDocument();
    expect(within(legend).getByText("55%")).toBeInTheDocument();
    expect(within(legend).getByText("Earlier versions")).toBeInTheDocument();
    expect(within(legend).getByText("91%")).toBeInTheDocument();
  });

  it("keeps span text out of the chart's series names, which the tooltip can write as HTML", () => {
    const hostile = "<img src=x onerror=alert(1)>";
    const base = explanation().result;
    state.query = loaded(
      explanation({
        result: {
          events: base.events.map((event) =>
            event.id === PROMPT_EVENT ? { ...event, label: hostile } : event,
          ),
        },
      }),
    );
    renderPage();
    const { series } = state.apex.at(-1);
    expect(series).toHaveLength(5);
    for (const { name } of series) {
      expect(name).not.toContain(hostile);
      expect(name).not.toMatch(/[<>]/);
    }
    // The label still reaches the legend, as React text.
    expect(
      within(screen.getByTestId("why-fork-legend")).getByText(hostile),
    ).toBeInTheDocument();
  });

  it("uses the shared axis colours, and the stock tooltip until its readout can be placed", () => {
    renderPage();
    const { options } = state.apex.at(-1);
    expect(options.chart.foreColor).toBe(theme.palette.text.secondary);
    expect(options.grid.borderColor).toBe(theme.palette.divider);
    expect(options.tooltip.enabled).toBe(true);
  });

  it.each([
    [
      "hour",
      ["Overall64%", "Share on the new setting10%"],
      "Nov 25, 00:00 UTC",
    ],
    // A daily point is its day, with no time of day.
    ["day", ["Overall64%"], "Nov 25 ·"],
  ])(
    "reads the share measured at midnight for a %s point only when the points are hours",
    (bucket, rows, when) => {
      // The ramp measured midnight at 10%; a daily point holds that whole
      // day, so it is not paired with one hour's share.
      const base = explanation();
      state.query = loaded(
        explanation({
          request: {
            ...base.request,
            window: { ...base.request.window, bucket },
          },
          result: {
            events: base.result.events.map((event) =>
              event.id === PROMPT_EVENT
                ? {
                    ...event,
                    ramp: [
                      ...event.ramp,
                      { t: "2026-11-25T00:00:00+00:00", share: 0.1 },
                    ],
                  }
                : event,
            ),
          },
        }),
      );
      renderPage();
      const { mounted } = state.apex.at(-1).options.chart.events;
      act(() => {
        mounted(null, {
          globals: {
            translateX: 40,
            gridWidth: 360,
            translateY: 20,
            gridHeight: 160,
          },
        });
      });
      // Nov 25 00:00 is 48 of the plot's 72 hours in.
      fireEvent.mouseMove(screen.getByTestId("why-fork-hover"), {
        clientX: (48 / 72) * 360,
      });
      const readout = screen.getByTestId("why-fork-readout");
      expect(readout).toHaveTextContent(when);
      expect(
        within(readout)
          .getAllByTestId("why-fork-readout-row")
          .map((row) => row.textContent),
      ).toEqual(rows);
    },
  );

  it("draws the project's releases in view, read over the window", () => {
    state.releases = [
      { id: "m0", name: "v1.3.0", t: Date.parse("2026-11-01T00:00:00Z") },
      { id: "m1", name: "v1.4.2", t: Date.parse("2026-11-25T10:00:00Z") },
    ];
    renderPage();
    const { options } = state.apex.at(-1);
    const labels = options.annotations.xaxis
      .map((a) => a.label?.text)
      .filter(Boolean);
    expect(labels).toContain("v1.4.2 · Nov 25");
    // Before the first point: not drawn.
    expect(labels.some((text) => text.startsWith("v1.3.0"))).toBe(false);
    // Screen readers hear the releases drawn, by name and day.
    expect(
      screen.getByRole("img", { name: /^The number over time/ }),
    ).toHaveAccessibleName(
      "The number over time, with the change that leads. Releases: v1.4.2 on Nov 25",
    );
    expect(state.releaseCalls.at(-1)).toEqual({
      projectId: "p1",
      window: explanation().request.window,
      options: { enabled: true },
    });
  });

  it("marks the day a model took another's place, also when nothing moved", () => {
    const base = noiseExplanation();
    const first = Date.parse(base.result.series.points[0].t);
    const at = new Date(first + 60 * 60 * 1000).toISOString();
    const events = [
      {
        id: "model:openai/gpt-5.1:1",
        kind: "model",
        label: "gpt-4o → gpt-5.1",
        at,
        ref: "openai/gpt-5.1",
        diff: { replaces: "openai/gpt-4o", model: "openai/gpt-5.1" },
      },
    ];
    state.query = loaded({ ...base, result: { ...base.result, events } });
    renderPage();
    const { options } = state.apex.at(-1);
    const labels = options.annotations.xaxis.map((a) => a.label?.text);
    expect(labels).toEqual([expect.stringMatching(/^gpt-4o → gpt-5\.1 · /)]);
  });

  it("draws no release lines when the list gives none", () => {
    renderPage();
    const { options } = state.apex.at(-1);
    // Only the onset line and the rollout band.
    expect(options.annotations.xaxis).toHaveLength(2);
    expect(
      screen.getByRole("img", { name: /^The number over time/ }),
    ).toHaveAccessibleName("The number over time, with the change that leads");
  });

  it("puts the cause's marker under the chart, filled", () => {
    renderPage();
    const row = screen.getByTestId("why-change-markers");
    const markers = within(row).getAllByTestId("why-change-marker");
    // The model change landed after the last point, so only the cause shows.
    expect(markers).toHaveLength(1);
    expect(markers[0]).toHaveAttribute("data-fill", "filled");
    expect(within(row).getByText("Prompt v2.4")).toBeInTheDocument();
  });

  it("says under All changes (N) what the count leaves out", () => {
    const events = [
      {
        id: "kb:9:20261120T0000",
        kind: "kb",
        at: "2026-11-20T00:00:00+00:00",
        label: "Shipping FAQ",
      },
    ];
    state.recent = { events, partial: ["Speech"], range: null };
    const { unmount } = renderPage();
    expect(
      screen.getByRole("button", { name: /^All changes \(\d+\)$/ }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("why-hero-partial")).toHaveTextContent(
      /^Speech changes not checked: too much data$/,
    );
    unmount();
    // Nothing to say when the two weeks were read whole.
    state.recent = { events, partial: [], range: null };
    const whole = renderPage();
    expect(screen.queryByTestId("why-hero-partial")).toBeNull();
    whole.unmount();
    // The two weeks could not all be read: no count, and why.
    state.recent = {
      events: null,
      partial: [],
      short: true,
      unread: ["Prompt"],
      range: null,
    };
    renderPage();
    expect(
      screen.getByRole("button", { name: "All changes" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("why-hero-partial")).toHaveTextContent(
      /^Prompt changes of the last 14 days could not be read$/,
    );
  });

  it("lines the markers up with the plot once the chart reports it", () => {
    renderPage();
    const { mounted } = state.apex.at(-1).options.chart.events;
    act(() => {
      mounted(null, { globals: { translateX: 40, gridWidth: 360 } });
    });
    const dot = screen.getByTestId("why-change-marker");
    // The cause sits on the onset: 46 of the plot's 72 hours in.
    expect(parseFloat(getComputedStyle(dot).left)).toBeCloseTo(
      40 + (46 / 72) * 360,
    );
    expect(plotBox({})).toBeNull();
    expect(plotBox({ globals: { translateX: 40, gridWidth: 0 } })).toBeNull();
    // The plot's lower edge, for the main marker's dashed line.
    expect(
      plotBox({
        globals: {
          translateX: 40,
          gridWidth: 360,
          translateY: 10,
          gridHeight: 150,
        },
      }),
    ).toEqual({ left: 40, width: 360, bottom: 160 });
  });
});

describe("A chip's popover", () => {
  it("shows the cause, when it landed and the two groups", () => {
    renderPage();
    const chip = screen.getByRole("button", { name: "Prompts, Cause" });
    expect(chip).toHaveAttribute("aria-haspopup", "dialog");
    expect(chip).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(chip);
    expect(chip).toHaveAttribute("aria-expanded", "true");
    const popover = screen.getByTestId("why-chip-popover");
    expect(
      within(popover).getByText("Prompt v2.4 · Nov 24, 22:10 UTC"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("dialog", { name: "Prompt v2.4 · Nov 24, 22:10 UTC" }),
    ).toContainElement(popover);
    expect(within(popover).getByText("Earlier versions")).toBeInTheDocument();
    expect(
      within(popover).queryByRole("button", { name: "Check it" }),
    ).toBeNull();
  });

  it("offers Check it, not yet available, on a change nobody checked", () => {
    state.query = loaded(
      explanation({ result: { sources: ALL_STATES_SOURCES, lanes: [] } }),
    );
    renderPage();
    fireEvent.click(
      screen.getByRole("button", { name: "KB (Knowledge base), Not checked" }),
    );
    const popover = screen.getByTestId("why-chip-popover");
    expect(
      within(popover).getByTestId("why-mini-timeline"),
    ).toBeInTheDocument();
    expect(
      within(popover).getByRole("button", { name: "Check it" }),
    ).toBeDisabled();
    // The reason for the disabled button is reachable by keyboard.
    expect(within(popover).getByTestId("why-check-it")).toHaveAttribute(
      "tabindex",
      "0",
    );
  });

  it("says a lane with no data source is not connected", () => {
    renderPage();
    fireEvent.click(
      screen.getByRole("button", { name: "Gateway, Not connected" }),
    );
    expect(
      screen.getByText("No data source is connected for this yet."),
    ).toBeInTheDocument();
  });

  it("offers a way to connect a lane with no data source", () => {
    renderPage();
    fireEvent.click(
      screen.getByRole("button", { name: "Gateway, Not connected" }),
    );
    const connect = screen.getByTestId("why-chip-connect");
    expect(connect).toHaveTextContent(/^Connect in Gateway$/);
    expect(connect).toHaveAttribute("href", "/dashboard/gateway");
  });

  it("wraps a long change name so its time stays in view", () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Prompts, Cause" }));
    const title = screen.getByTestId("why-chip-title");
    expect(title).toHaveTextContent("Nov 24, 22:10 UTC");
    expect(title).not.toHaveStyle({ whiteSpace: "nowrap" });
  });
});

describe("Guard next version", () => {
  // The prompt cause ramped up on the spans, so its runs can be split.
  const guarded = () => {
    const base = explanation();
    return explanation({
      result: {
        events: base.result.events.map((event) =>
          event.id === PROMPT_EVENT
            ? { ...event, ramp: rampDay("2026-11-25", 0.6) }
            : event,
        ),
      },
    });
  };

  it("saves the failing runs from the ⋯ menu and opens Simulate from the toast", async () => {
    state.query = loaded(guarded());
    vi.mocked(guardNextVersion).mockResolvedValue({
      saved: 4,
      existing: false,
      simulate_url: "/dashboard/simulate/scenarios/s1",
      dataset_url: "/dashboard/develop/d1?tab=data",
    });
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Guard next version" }),
    );
    await waitFor(() => expect(guardNextVersion).toHaveBeenCalledWith("e1"));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Saved 4 failing conversations as a dataset and a Simulate scenario. The next version is tested on them before release.",
        expect.objectContaining({ variant: "success" }),
      ),
    );
    const { action } = vi.mocked(enqueueSnackbar).mock.calls.at(-1)[1];
    render(<MemoryRouter>{action()}</MemoryRouter>);
    expect(
      screen.getByRole("button", { name: "Open in Simulate" }),
    ).toBeInTheDocument();
  });

  it("is not offered to a viewer, nor without a ramped prompt or model", () => {
    state.query = loaded(guarded());
    renderPage(URL, { role: "workspace_viewer" });
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(
      screen.queryByRole("menuitem", { name: "Guard next version" }),
    ).toBeNull();
    cleanup();
    const base = explanation();
    state.query = loaded(
      explanation({
        result: {
          events: base.result.events.map((event) =>
            event.id === PROMPT_EVENT ? { ...event, ramp: null } : event,
          ),
        },
      }),
    );
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(
      screen.queryByRole("menuitem", { name: "Guard next version" }),
    ).toBeNull();
  });
});

describe("Release markers", () => {
  it("opens the release marker drawer from the Agent chip while it shows Connect", () => {
    renderPage();
    fireEvent.click(
      screen.getByRole("button", { name: "Agent versions, Not connected" }),
    );
    const drawer = screen.getByRole("dialog", { name: "Mark a change" });
    // Opened to connect the Agent lane, it starts with the CI call open.
    expect(within(drawer).getByLabelText("Shell (curl)")).toBeInTheDocument();
    expect(screen.queryByTestId("why-chip-popover")).toBeNull();
  });

  it("opens the drawer from the page's menu too, as Mark a change", () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Mark a change" }));
    const drawer = screen.getByRole("dialog", { name: "Mark a change" });
    // From the menu, the form comes first and the CI call is one click away.
    expect(within(drawer).queryByLabelText("Shell (curl)")).toBeNull();
    expect(
      within(drawer).getByRole("button", { name: "Send from CI" }),
    ).toBeInTheDocument();
  });

  it("closes the drawer when the user moves to another project's explanation", async () => {
    function GoToOtherProject() {
      const navigate = useNavigate();
      return (
        <button
          type="button"
          onClick={() => navigate("/dashboard/insights/p2/reports/why/e9")}
        >
          go
        </button>
      );
    }
    render(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={[URL]}>
            <GoToOtherProject />
            <Routes>
              <Route
                path="/dashboard/insights/:observeId/reports/why/:explanationId"
                element={<WhyPage />}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Mark a change" }));
    expect(
      screen.getByRole("dialog", { name: "Mark a change" }),
    ).toBeInTheDocument();

    state.query = loaded(explanation({ id: "e9", project_id: "p2" }));
    // The open drawer hides the page from the accessibility tree.
    fireEvent.click(screen.getByText("go"));
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Mark a change" }),
      ).toBeNull(),
    );
  });

  it("does not reopen the drawer or a chip's popover on coming back", async () => {
    const OTHER = "/dashboard/insights/p2/reports/why/e9";
    function Moves() {
      const navigate = useNavigate();
      const { pathname } = useLocation();
      return (
        <>
          <button type="button" onClick={() => navigate(OTHER)}>
            go
          </button>
          <button type="button" onClick={() => navigate(-1)}>
            back
          </button>
          <div data-testid="where">{pathname}</div>
        </>
      );
    }
    render(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={[URL]}>
            <Moves />
            <Routes>
              <Route
                path="/dashboard/insights/:observeId/reports/why/:explanationId"
                element={<WhyPage />}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    const drawer = () =>
      screen.queryByRole("dialog", { name: "Mark a change" });
    // Away to another project's explanation, then Back to this one.
    const roundTrip = async () => {
      state.query = loaded(explanation({ id: "e9", project_id: "p2" }));
      fireEvent.click(screen.getByText("go"));
      await waitFor(() =>
        expect(screen.getByTestId("where")).toHaveTextContent(OTHER),
      );
      await waitFor(() => {
        expect(drawer()).toBeNull();
        expect(screen.queryByTestId("why-chip-popover")).toBeNull();
      });
      state.query = loaded(explanation());
      fireEvent.click(screen.getByText("back"));
      await waitFor(() =>
        expect(screen.getByTestId("where")).toHaveTextContent(URL),
      );
    };

    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Mark a change" }));
    expect(drawer()).toBeInTheDocument();
    await roundTrip();
    expect(drawer()).toBeNull();

    fireEvent.click(
      await screen.findByRole("button", { name: "Prompts, Cause" }),
    );
    expect(screen.getByTestId("why-chip-popover")).toBeInTheDocument();
    await roundTrip();
    expect(screen.queryByTestId("why-chip-popover")).toBeNull();
  });

  it("offers Compare after the scope", () => {
    renderPage();
    expect(
      screen.getByRole("button", { name: "Compare When it started: Nov 24" }),
    ).toBeEnabled();
  });

  it("names the release a saved comparison was read around on Compare", () => {
    state.query = loaded(comparedExplanation());
    renderPage();
    expect(screen.getByTestId("why-scope-compare")).toHaveTextContent(
      /^Compare Before v1\.4\.2$/,
    );
  });

  it("says what a comparison around a release was read against", () => {
    state.query = loaded(comparedExplanation());
    renderPage();
    expect(screen.getByTestId("why-scope-baseline")).toHaveTextContent(
      BASELINE_SOURCE.word,
    );
    // The baseline row is not a lane: the strip still has eight chips.
    expect(within(strip()).getAllByRole("button")).toHaveLength(8);
  });

  it("says nothing about a baseline for an explanation that compares no release", () => {
    renderPage();
    expect(screen.queryByTestId("why-scope-baseline")).toBeNull();
  });
});

describe("The behaviour section", () => {
  it("opens on the next explanation as that one starts, not as the last was left", async () => {
    function OpenNext() {
      const navigate = useNavigate();
      return (
        <button
          type="button"
          onClick={() => navigate("/dashboard/insights/p1/reports/why/e2")}
        >
          Open e2
        </button>
      );
    }
    // A new mix of requests: its section starts folded to its title.
    state.query = loaded(
      explanation({ result: { family: "users", behaviour: behaviour() } }),
    );
    render(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={[URL]}>
            <OpenNext />
            <Routes>
              <Route
                path="/dashboard/insights/:observeId/reports/why/:explanationId"
                element={<WhyPage />}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    expect(
      screen.getByRole("button", { name: "Show How new requests differ" }),
    ).toHaveAttribute("aria-expanded", "false");

    // The next one, already read: a change to the agent, never folded.
    state.query = loaded(
      explanation({ id: "e2", result: { behaviour: behaviour() } }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Open e2" }));
    expect(
      await screen.findByRole("heading", {
        level: 3,
        name: "What the agent does differently",
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("list", {
        name: "Measures, without and with the change",
      }),
    ).toBeInTheDocument();
  });
});

describe("The scope", () => {
  // Opened from a view with filters on, as the entry link sets it.
  const FILTERED = {
    pathname: URL,
    state: { filters: [{ key: "attr:language", op: "eq", value: "Spanish" }] },
  };

  it("says Whole project for a question about the whole project", () => {
    renderPage();
    expect(screen.getByTestId("why-scope-scope")).toHaveTextContent(
      /^Scope Whole project$/,
    );
    expect(screen.queryByTestId("why-scope-filter-0")).toBeNull();
    expect(screen.queryByTestId("why-scope-unfiltered")).toBeNull();
  });

  it("shows each filter the explanation was asked inside, instead of Whole project", async () => {
    state.query = loaded(scopedExplanation());
    renderPage();
    const language = screen.getByTestId("why-scope-filter-0");
    expect(language).toHaveTextContent(/^Language is Spanish$/);
    // A long value is cut short on the chip; the tooltip shows it whole.
    fireEvent.mouseOver(language);
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("Language is Spanish");
    expect(screen.getByTestId("why-scope-filter-1")).toHaveTextContent(
      /^Service is checkout$/,
    );
    expect(screen.queryByTestId("why-scope-scope")).toBeNull();
    // The project's own text: no event carries it.
    const sent = JSON.stringify(
      vi.mocked(trackEvent).mock.calls.map(([, properties]) => properties),
    );
    expect(sent).not.toContain("Spanish");
    expect(sent).not.toContain("checkout");
  });

  it("says Unfiltered when opened from a filtered view and the explanation has no scope", async () => {
    renderPage(FILTERED);
    const chip = screen.getByTestId("why-scope-unfiltered");
    expect(chip).toHaveTextContent(/^Unfiltered$/);
    expect(chip).toHaveAttribute("tabindex", "0");
    expect(screen.getByTestId("why-scope-scope")).toBeInTheDocument();
    fireEvent.mouseOver(chip);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Uses all sessions. Your filter is not applied.",
    );
  });

  it("names the Topics filter that stays on in the Unfiltered chip's tooltip", async () => {
    // The design: "Your Topics filter (<filter>) stays on in Topics. This
    // explanation uses every session in the scope."
    renderPage({
      ...FILTERED,
      state: { ...FILTERED.state, filterWords: ["Status is ERROR"] },
    });
    fireEvent.mouseOver(screen.getByTestId("why-scope-unfiltered"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Your Topics filter (Status is ERROR) stays on in Topics. This explanation uses every session in the scope.",
    );
  });

  it("does not say Unfiltered when the explanation has its own filters", () => {
    state.query = loaded(scopedExplanation());
    renderPage(FILTERED);
    expect(screen.queryByTestId("why-scope-unfiltered")).toBeNull();
    expect(screen.getByTestId("why-scope-filter-0")).toBeInTheDocument();
  });

  it.each([
    ["no state", URL],
    ["no filters", { pathname: URL, state: { from: "ask" } }],
    ["an empty filter list", { pathname: URL, state: { filters: [] } }],
  ])("does not say Unfiltered with %s", (_label, entry) => {
    renderPage(entry);
    expect(screen.queryByTestId("why-scope-unfiltered")).toBeNull();
  });
});

// Verdicts other than the prompt cause, as the explain stage saves them.
const noiseExplanation = () =>
  explanation({
    family: "noise",
    result: {
      family: "noise",
      verdict: {
        kind: "noise",
        headline: "Not a real change",
        sentence: "Task completion stays within its normal ups and downs.",
      },
      change: { ...explanation().result.change, is_noise: true },
      cause_event_id: null,
      confidence: null,
    },
  });

const overlapExplanation = (result = {}) =>
  explanation({
    family: null,
    result: {
      family: null,
      verdict: {
        kind: "overlap",
        headline: "Can't separate yet: 2 changes landed together",
        sentence: "Prompt v2.4 and claude-haiku-5-5 landed within an hour.",
      },
      cause_event_id: null,
      confidence: "cant_separate",
      ...result,
    },
  });

// A topic's resolution rate, as "Why it dropped" on Topics saves it.
const topicExplanation = (metric = {}) => {
  const base = explanation();
  const topic = {
    type: "topic_measure",
    id: "resolution_rate",
    topic_id: "refund-status",
    lens: "want",
    name: "Refund status",
    ...metric,
  };
  return explanation({
    metric: topic,
    label: "Resolution rate",
    request: { ...base.request, metric: topic, label: "Resolution rate" },
  });
};

describe("A topic's filters and groups", () => {
  // Asked inside one Topics filter: the server keeps only how many.
  const filteredTopic = () => {
    const base = topicExplanation();
    return {
      ...base,
      request: {
        ...base.request,
        scope: { topic_id: "refund-status", filter_count: 1 },
      },
    };
  };

  it("names each filter for the person who started it from Topics", async () => {
    state.query = loaded(filteredTopic());
    renderPage({
      pathname: URL,
      state: {
        from: "topics",
        scopeId: "e1",
        filterWords: ["Status is ERROR"],
      },
    });
    const chip = screen.getByTestId("why-scope-filter-0");
    expect(chip).toHaveTextContent(/^Status is ERROR$/);
    fireEvent.mouseOver(chip);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Status is ERROR · only these sessions are counted",
    );
    expect(screen.queryByTestId("why-scope-unfiltered")).toBeNull();
  });

  it.each([
    ["no words", URL],
    [
      "words for another explanation",
      {
        pathname: URL,
        state: { scopeId: "e2", filterWords: ["Status is ERROR"] },
      },
    ],
  ])("says how many filters it was asked inside with %s", (_label, entry) => {
    state.query = loaded(filteredTopic());
    renderPage(entry);
    expect(screen.getByTestId("why-scope-filter-0")).toHaveTextContent(
      /^1 Topics filter$/,
    );
    expect(screen.queryByText("Status is ERROR")).toBeNull();
  });

  it("splits a topic's change by another attribute the run kept, with no read", () => {
    const base = topicExplanation();
    const channel = serviceSplit({}, { segment_key: "attr:channel" });
    const plan = serviceSplit(EVEN_SPLIT);
    state.query = loaded({
      ...base,
      result: {
        ...base.result,
        decompose: {
          ...channel,
          scored: [
            { key: "attr:channel", score: 40, even: false },
            { key: "attr:plan", score: 2, even: true },
          ],
          splits: { "attr:channel": channel.split, "attr:plan": plan.split },
        },
      },
    });
    renderPage();
    const more = screen.getByTestId("why-where-more-even");
    expect(more).toHaveTextContent(/^1 more split: even$/);
    // It opens to name each even split, as the design's line does.
    expect(more).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(more);
    expect(more).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("why-where-even-list")).toHaveTextContent(
      "plan: even",
    );
    fireEvent.click(screen.getByTestId("why-where-kept-picker"));
    fireEvent.click(screen.getByRole("menuitem", { name: "plan" }));
    expect(screen.getByTestId("why-where-answer")).toHaveTextContent(
      "Even across plans · −31 overall",
    );
    expect(screen.getByTestId("why-where-kept-picker")).toHaveTextContent(
      "Split by: plan",
    );
  });

  it("counts a topic's groups in its own unit in the bars' tooltip", async () => {
    // The prompt change measured as the cause, on a topic.
    const base = breakdownExplanation();
    const topic = {
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: "refund-status",
      lens: "want",
      name: "Refund status",
      unit: "sessions",
    };
    state.query = loaded({
      ...base,
      metric: topic,
      request: { ...base.request, metric: topic },
    });
    renderPage();
    fireEvent.mouseOver(screen.getByTestId("why-paired-bars"));
    const tip = await screen.findByRole("tooltip", {}, { timeout: 3000 });
    expect(tip).toHaveTextContent(
      "Prompt v2.4: 55% · ±1.9 points · 1,200 sessions",
    );
    expect(tip).not.toHaveTextContent("traces");
  });
});

describe("A topic's change within what chance gives", () => {
  const SENTENCE =
    "Refund status was 27% (79 sessions) before and 16% (90) after. Set " +
    "beside the changes of the 13 other topics tested with it, a gap this " +
    "size is within what chance gives.";
  // As the run saves one: both levels with their sessions, and no onset.
  const withinChance = () => {
    const base = topicExplanation({ higher_is_better: true });
    const day = (d) => `2026-11-${d}T00:00:00+00:00`;
    return {
      ...base,
      result: {
        ...base.result,
        family: "noise",
        cause_event_id: null,
        confidence: null,
        odds: null,
        waterfall: [],
        verdict: {
          kind: "noise",
          headline: "Not a real change",
          sentence: SENTENCE,
        },
        checks: [
          {
            id: "timing",
            label: "More than chance",
            state: "fail",
            text: SENTENCE,
          },
        ],
        change: {
          onset: null,
          is_noise: true,
          p: 0.04,
          among: { q: 0.75, topics: 14 },
          normal_band: { lo: null, hi: null, method: "none" },
          segments: [
            { start: day(18), end: day(24), mean: 26.6, n: 79 },
            { start: day(25), end: day(30), mean: 15.6, n: 90 },
          ],
        },
        decompose: serviceSplit({
          before: 26.6,
          after: 15.6,
          delta: -11,
          delta_display: -11,
        }),
      },
    };
  };

  it("keeps its numbers in grey, and says so on the page", async () => {
    state.query = loaded(withinChance());
    renderPage();
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: "Did Refund status change?",
      }),
    ).toBeInTheDocument();
    const badge = screen.getByTestId("why-delta");
    expect(badge).toHaveTextContent(/^16%↓11$/);
    const grey = { color: theme.palette.text.secondary };
    expect(within(badge).getByText("16%")).toHaveStyle(grey);
    expect(within(badge).getByText("↓11")).toHaveStyle(grey);
    expect(screen.getByTestId("why-not-real")).toHaveTextContent(SENTENCE);
    fireEvent.mouseOver(badge);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "27% → 16% · Before Nov 18–24 · After Nov 25–30",
    );
  });

  // Under "Not a real change" stood "Where it changed" and "Possible: Model".
  it("names a change of these days, and no possible cause", () => {
    const quiet = withinChance();
    quiet.result.sources = [
      {
        source: "model",
        state: "not_tested",
        word: "gpt-4 → gpt-5, Nov 26, not checked",
        event_id: "model:gpt-5",
      },
    ];
    state.query = loaded(quiet);
    renderPage();
    const labels = () =>
      screen
        .getAllByTestId("why-group-label")
        .map((label) => label.textContent);
    expect(labels()).toEqual(["In these days"]);
    expect(
      screen.getByRole("button", { name: "Model & provider, In these days" }),
    ).toBeInTheDocument();
    cleanup();
    // One that is real could be its cause.
    quiet.result.verdict = { kind: "timing", headline: "Not sure yet" };
    state.query = loaded(quiet);
    renderPage();
    expect(labels()).toEqual(["Possible"]);
  });

  // The page counts 169 sessions; its chart drew 159 and did not say so.
  it("says which day the chart and the groups leave out", () => {
    const partly = withinChance();
    const points = [
      { t: "2026-11-18T00:00:00+00:00", value: 26.6, n: 79 },
      { t: "2026-11-25T00:00:00+00:00", value: 17.5, n: 80 },
    ];
    const read = { ...partly.result.series, unit: "%", points };
    partly.result.series = { ...read, as_of: "2026-11-30T00:00:00+00:00" };
    partly.result.change.segments[1].end = "2026-11-30T21:59:59+00:00";
    partly.result.topic_evidence = [
      { key: "model", groups: [{ label: "gpt-4", value: 18, n: 111 }] },
    ];
    const row = { kind: "value", r0: 26, r1: 18, change: -8 };
    partly.result.decompose = serviceSplit({
      even: true,
      worst: null,
      segments: [
        { ...row, key: "checkout", n0: 40, n1: 50 },
        { ...row, key: "refunds", n0: 39, n1: 30 },
      ],
    });
    state.query = loaded(partly);
    renderPage();
    expect(screen.getByTestId("why-undrawn")).toHaveTextContent(
      "Nov 30 is not on the chart, as the day was not over. The numbers above count it: 10 sessions.",
    );
    const inside = screen.getByRole("region", { name: "Topic evidence" });
    expect(inside).toHaveTextContent(
      "with at least five observations, without Nov 30. Comparisons",
    );
    cleanup();
    // With every day read whole, neither says anything.
    points[1].n = 90;
    partly.result.decompose.split.segments[1].n1 = 40;
    state.query = loaded(partly);
    renderPage();
    expect(screen.queryByTestId("why-undrawn")).toBeNull();
    expect(
      screen.getByRole("region", { name: "Topic evidence" }),
    ).not.toHaveTextContent("without");
  });

  it("still shows how it splits, with no row in red", () => {
    state.query = loaded(withinChance());
    renderPage();
    expect(
      screen.queryByRole("region", { name: "Where it changed" }),
    ).toBeNull();
    const where = screen.getByRole("region", { name: "How it splits" });
    expect(within(where).getByTestId("why-where-answer")).toHaveTextContent(
      "checkout −37 · overall −11",
    );
    const worst = within(where).getByText("−37");
    expect(worst).toHaveStyle({ color: theme.palette.text.secondary });
    // A real change of the same size keeps its colour.
    cleanup();
    const real = withinChance();
    real.result.change = {
      ...real.result.change,
      is_noise: false,
      onset: { t: "2026-11-25T00:00:00+00:00", delta: -11 },
    };
    state.query = loaded(real);
    renderPage();
    expect(screen.getByText("−37")).toHaveStyle({
      color: theme.palette.status.danger.solid,
    });
    expect(screen.queryByTestId("why-not-real")).toBeNull();
  });

  // Of a cost nothing tells either: it is explained for its size, in grey.
  it("gives a change that nothing tested no colour, and says so", async () => {
    const cost = withinChance();
    cost.request.metric = {
      ...cost.request.metric,
      id: "cost_per_session",
      higher_is_better: false,
    };
    cost.result = {
      ...cost.result,
      family: "agent",
      verdict: { kind: "timing", headline: "Not sure yet" },
      series: { ...cost.result.series, unit: "USD" },
      change: {
        ...cost.result.change,
        is_noise: false,
        p: null,
        among: null,
        onset: { t: "2026-11-25T00:00:00+00:00", delta: 0.05, p: null },
        segments: [
          { ...cost.result.change.segments[0], mean: 0.1 },
          { ...cost.result.change.segments[1], mean: 0.15 },
        ],
      },
    };
    state.query = loaded(cost);
    renderPage();
    const badge = screen.getByTestId("why-delta");
    expect(within(badge).getByText("↑$0.05")).toHaveStyle({
      color: theme.palette.text.secondary,
    });
    expect(screen.getByText("−37")).toHaveStyle({
      color: theme.palette.text.secondary,
    });
    fireEvent.mouseOver(badge);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Not tested, so it may be chance",
    );
  });
});

const crumbs = () => {
  const nav = screen.getByRole("navigation", { name: "Breadcrumb" });
  return within(nav)
    .getAllByRole("listitem")
    .map((item) => item.textContent);
};

// Topics on, with its built-in lens named as the project names it.
const LIVE_TOPICS = {
  data: {
    status: "live",
    lenses: [{ id: "want", name: "What users want" }],
  },
  isLoading: false,
};

describe("The breadcrumb", () => {
  it("starts at the Insights tab and names the project's changes, with the question under it", () => {
    renderPage();
    const nav = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(crumbs()).toEqual(["Insights", "What changed"]);
    // The tab the page sits under, as the design's first crumb.
    expect(within(nav).getByRole("link", { name: "Insights" })).toHaveAttribute(
      "href",
      paths.dashboard.insightsHub.tab("p1", "reports"),
    );
    const changes = within(nav).getByRole("link", {
      name: "What changed",
    });
    expect(changes).toHaveAttribute(
      "href",
      paths.dashboard.insightsHub.whyList("p1"),
    );
    // Plain crumbs: no arrow, and the question is its own row, not a crumb.
    expect(nav.querySelector("svg")).toBeNull();
    expect(within(nav).queryByRole("heading")).toBeNull();
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: "Why did Task completion drop from 92% to 61%?",
      }),
    ).toBeInTheDocument();
    fireEvent.click(changes);
    expect(screen.getByText("changes page")).toBeInTheDocument();
  });

  it("names a topic's explanation by its topic and opens the live topic over the same days", () => {
    state.query = loaded(topicExplanation());
    renderPage();
    expect(crumbs()).toEqual(["Insights", "Refund status"]);
    // Asked of the topic, as its card and Share ask it.
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: "Why did Refund status drop from 92% to 61%?",
      }),
    ).toBeInTheDocument();
    const href = screen
      .getByRole("link", { name: "Refund status" })
      .getAttribute("href");
    const target = new window.URL(href, "http://localhost");
    expect(target.pathname).toBe(
      paths.dashboard.insightsHub.topic("p1", "want", "refund-status"),
    );
    // The topic page reads a live topic only with source=live.
    expect(Object.fromEntries(target.searchParams)).toEqual({
      source: "live",
      measure: "resolution_rate",
      start: "2026-11-18T00:00:00+00:00",
      end: "2026-12-02T00:00:00+00:00",
    });
    expect(screen.queryByRole("link", { name: "What changed" })).toBeNull();
  });

  it("links nowhere to a topic that is no longer in the project", () => {
    const topicLinks = () =>
      screen
        .queryAllByRole("link")
        .map((link) => link.getAttribute("href"))
        .filter((href) => href.includes("refund-status"));
    state.query = loaded(topicExplanation());
    renderPage();
    expect(topicLinks()).not.toEqual([]);
    cleanup();
    state.query = loaded({ ...topicExplanation(), topic_gone: true });
    renderPage();
    expect(topicLinks()).toEqual([]);
    // It is still named, and its explanation still read.
    expect(crumbs()).toEqual(["Insights", "Refund status"]);
    expect(
      screen.getByRole("region", { name: "Topic evidence" }),
    ).toHaveTextContent("This topic is no longer in the project.");
    expect(screen.queryByRole("link", { name: "Open topic" })).toBeNull();
  });

  it("keeps a report sample's topic crumb on its saved run", () => {
    state.query = loaded(topicExplanation({ run_id: "r1" }));
    renderPage();
    expect(screen.getByRole("link", { name: "Refund status" })).toHaveAttribute(
      "href",
      `${paths.dashboard.insightsHub.topic("p1", "want", "refund-status")}?run=r1`,
    );
  });

  it("returns a weekly card to its project list and shows a compact question", () => {
    renderPage({ pathname: URL, state: { from: "weekly-changes" } });
    // The list first, then the number it explains, as its card names it.
    expect(crumbs()).toEqual(["What changed", "Task completion"]);
    expect(screen.queryByRole("link", { name: "Insights" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Task completion" })).toBeNull();
    expect(screen.getByRole("link", { name: "What changed" })).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/reports/why",
    );
    // The page's sections title themselves at level 2 too, so the question
    // is found by its name.
    const question = screen.getByRole("heading", {
      level: 2,
      name: "Why did Task completion drop from 92% to 61%?",
    });
    expect(question).toHaveTextContent(/^Why did Task completion drop\?$/);
    expect(question).toHaveAccessibleName(
      "Why did Task completion drop from 92% to 61%?",
    );
  });

  it("returns a topic's weekly card to the project's changes, then names the topic", () => {
    state.query = loaded(topicExplanation());
    renderPage({ pathname: URL, state: { from: "weekly-changes" } });
    expect(crumbs()).toEqual(["What changed", "Refund status"]);
    // The card's own question, its levels in the heading's name.
    const question = screen.getByRole("heading", {
      level: 2,
      name: "Why did Refund status drop from 92% to 61%?",
    });
    expect(question).toHaveTextContent(/^Why did Refund status drop\?$/);
    expect(screen.getByRole("link", { name: "What changed" })).toHaveAttribute(
      "href",
      paths.dashboard.insightsHub.whyList("p1"),
    );
    expect(screen.queryByRole("link", { name: "Insights" })).toBeNull();
  });

  it("starts at the screen that opened it (ask)", () => {
    renderPage({ pathname: URL, state: { from: "ask" } });
    expect(crumbs()).toEqual(["Ask", "What changed"]);
    const back = screen.getByRole("link", { name: "Ask" });
    expect(back).toHaveAttribute("href", "/dashboard/insights/p1/ask");
    expect(screen.queryByRole("link", { name: "Insights" })).toBeNull();
    fireEvent.click(back);
    expect(screen.getByText("ask tab page")).toBeInTheDocument();
  });

  it("goes back to the Ask page that opened it, when it is this project's", () => {
    renderPage({
      pathname: URL,
      state: { from: "ask", back: "/dashboard/insights/p1/ask/run-7" },
    });
    expect(screen.getByRole("link", { name: "Ask" })).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/ask/run-7",
    );
  });

  it("goes back to the Ask run that opened it (?run=)", () => {
    renderPage({
      pathname: URL,
      state: { from: "ask", back: "/dashboard/insights/p1/ask?run=t-9" },
    });
    expect(screen.getByRole("link", { name: "Ask" })).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/ask?run=t-9",
    );
  });

  it.each([
    "/dashboard/insights/p2/ask/run-7",
    "/dashboard/observe",
    "https://example.com/dashboard/insights/p1/ask",
  ])("keeps the Ask tab as the way back for any other page (%s)", (back) => {
    renderPage({ pathname: URL, state: { from: "ask", back } });
    expect(screen.getByRole("link", { name: "Ask" })).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/ask",
    );
  });

  it.each(["list", "reports", "constructor"])(
    "starts at the Insights tab from a screen it has no crumb for (%s)",
    (from) => {
      renderPage({ pathname: URL, state: { from } });
      expect(crumbs()).toEqual(["Insights", "What changed"]);
      const changes = screen.getByRole("link", {
        name: "What changed",
      });
      expect(changes).toHaveAttribute(
        "href",
        "/dashboard/insights/p1/reports/why",
      );
    },
  );

  it("returns to the standalone overview when opened from Topics, through the topic's lens", () => {
    state.topicsConfig = LIVE_TOPICS;
    state.query = loaded(topicExplanation());
    renderPage({ pathname: URL, state: { from: "topics" } });
    expect(crumbs()).toEqual(["Topics", "What users want", "Refund status"]);
    // The lens opens the overview on that lens, as the topic's page does.
    const lens = screen.getByRole("link", { name: "What users want" });
    expect(lens).toHaveAttribute(
      "href",
      `${paths.dashboard.insightsHub.overview("p1")}?lens=want`,
    );
    const back = screen.getByRole("link", { name: "Topics" });
    expect(back).toHaveAttribute(
      "href",
      paths.dashboard.insightsHub.overview("p1"),
    );
    fireEvent.click(back);
    expect(screen.getByText("topics overview")).toBeInTheDocument();
  });

  it("names All topics in the crumbs, opening its lens on Topics", () => {
    state.topicsConfig = LIVE_TOPICS;
    state.query = loaded(
      topicExplanation({ topic_id: undefined, name: "All topics" }),
    );
    renderPage({ pathname: URL, state: { from: "topics" } });
    expect(crumbs()).toEqual(["Topics", "What users want", "All topics"]);
    expect(screen.getByRole("link", { name: "All topics" })).toHaveAttribute(
      "href",
      `${paths.dashboard.insightsHub.overview("p1")}?lens=want`,
    );
  });

  it("names a report topic's lens by the built-in name without Topics settings", () => {
    state.query = loaded(topicExplanation({ run_id: "r1" }));
    renderPage({ pathname: URL, state: { from: "topics" } });
    expect(crumbs()).toEqual(["Topics", "What users want", "Refund status"]);
  });

  it("holds the lens's place while the Topics settings are read", () => {
    state.topicsConfig = { data: undefined, isLoading: true };
    state.query = loaded(topicExplanation());
    renderPage({ pathname: URL, state: { from: "topics" } });
    expect(screen.getByTestId("why-crumb-lens-loading")).toBeInTheDocument();
    expect(crumbs()).toEqual(["Topics", "", "Refund status"]);
  });

  it("names no lens when not opened from Topics", () => {
    state.topicsConfig = LIVE_TOPICS;
    state.query = loaded(topicExplanation());
    renderPage({ pathname: URL, state: { from: "weekly-changes" } });
    expect(crumbs()).toEqual(["What changed", "Refund status"]);
    expect(screen.queryByText("What users want")).toBeNull();
  });

  it("keeps the way back on the page a Measure pick opens", async () => {
    const get = vi.spyOn(axios, "get").mockResolvedValue({
      data: { result: { metrics: [], has_more: false } },
    });
    const post = vi.spyOn(axios, "post").mockResolvedValue({
      data: { result: { id: "e2", status: "pending" } },
    });
    try {
      renderPage({ pathname: URL, state: { from: "ask" } });
      fireEvent.click(screen.getByTestId("why-scope-measure"));
      const menu = await screen.findByRole("menu");
      fireEvent.click(within(menu).getByRole("menuitem", { name: "Cost" }));
      await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
      // The page it opens still starts at Ask.
      await waitFor(() =>
        expect(trackEvent).toHaveBeenCalledWith(
          Events.whyExplainerViewed,
          expect.objectContaining({ explanation_id: "e2" }),
        ),
      );
      expect(crumbs()[0]).toBe("Ask");
      expect(screen.getByRole("link", { name: "Ask" })).toHaveAttribute(
        "href",
        "/dashboard/insights/p1/ask",
      );
    } finally {
      get.mockRestore();
      post.mockRestore();
    }
  });

  it("goes back to Observe from its graph, in history", () => {
    renderPage({
      pathname: URL,
      state: { from: "observe-graph", sourceProjectId: "p1" },
    });
    expect(crumbs()).toEqual(["Observe", "What changed"]);
    const back = screen.getByRole("link", { name: "Back to Observe" });
    expect(back).toHaveTextContent(/^Observe$/);
    expect(back).toHaveAttribute("href", paths.dashboard.observe);
  });

  it("starts at the Insights tab when Observe's graph was for another project", () => {
    renderPage({
      pathname: URL,
      state: { from: "observe-graph", sourceProjectId: "p9" },
    });
    expect(crumbs()).toEqual(["Insights", "What changed"]);
    expect(screen.queryByRole("link", { name: "Back to Observe" })).toBeNull();
  });

  it("keeps the way back when it moves to the explanation's own project", () => {
    renderPage({
      pathname: "/dashboard/insights/p2/reports/why/e1",
      state: { from: "ask" },
    });
    expect(screen.getByRole("link", { name: "Ask" })).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/ask",
    );
  });
});

describe("A topic's toolbar", () => {
  it("opens Measure, Scope and Compare as menus that keep the topic", async () => {
    state.query = loaded(topicExplanation());
    renderPage();
    expect(screen.getByTestId("why-scope-measure")).toHaveTextContent(
      /^Measure Resolution rate$/,
    );
    expect(screen.getByTestId("why-scope-scope")).toHaveTextContent(
      /^Scope Refund status$/,
    );
    const compare = screen.getByTestId("why-scope-compare");
    expect(compare).toHaveTextContent(/^Compare When it started: Nov 24$/);
    // Each is a button that opens its menu, with the menu's chevron.
    for (const id of [
      "why-scope-measure",
      "why-scope-scope",
      "why-scope-compare",
    ]) {
      const control = screen.getByTestId(id);
      expect(control.tagName).toBe("BUTTON");
      expect(control).toHaveAttribute("aria-haspopup", "menu");
      expect(control).toBeEnabled();
      expect(control.querySelector("svg")).not.toBeNull();
    }
    fireEvent.mouseOver(compare);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Before Nov 18–24 · After Nov 25–Dec 1",
    );
    // Only the Scope's topics are read before a menu opens, so its list is
    // there at once; the measures wait for Measure.
    expect(state.liveReads.map((read) => read.kind)).not.toContain("measures");
  });

  it("names a topic's other measure by itself, and keeps the topic in the question", () => {
    const saved = topicExplanation({
      id: "escalation_rate",
      measure_label: "Escalation rate",
    });
    delete saved.label;
    delete saved.request.label;
    state.query = loaded(saved);
    renderPage();
    expect(screen.getByTestId("why-scope-measure")).toHaveTextContent(
      /^Measure Escalation rate$/,
    );
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: "Why did Refund status · Escalation rate drop from 92% to 61%?",
      }),
    ).toBeInTheDocument();
  });

  it("says in Scope's tooltip which sessions the topic counts", async () => {
    state.query = loaded(topicExplanation());
    renderPage();
    fireEvent.mouseOver(screen.getByTestId("why-scope-scope"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Live topic$/,
    );
  });

  it("lists the lens's measures from Topics once Measure opens", async () => {
    state.liveAnswers = {
      measures: {
        isPending: false,
        isSuccess: true,
        data: {
          default: "resolution_rate",
          groups: [
            {
              id: "builtin",
              label: "Measures",
              items: [
                { id: "resolution_rate", label: "Resolution rate" },
                { id: "escalation_rate", label: "Escalation rate" },
              ],
            },
          ],
        },
      },
    };
    state.query = loaded(topicExplanation());
    renderPage();
    fireEvent.click(screen.getByTestId("why-scope-measure"));
    const menu = await screen.findByRole("menu");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual([
      "Resolution rate",
      "Escalation rate",
      // The lens has no eval measure: the Evals group says why.
      "No evals score this topic yet",
    ]);
    expect(
      state.liveReads.find((read) => read.kind === "measures"),
    ).toMatchObject({
      kind: "measures",
      params: { project_id: "p1", lens: "want" },
    });
  });

  it("shows a report sample's controls as set values while Topics is off", async () => {
    // Topics' settings answer 404 as its lens reads would; the report
    // sample is still shown under its own switch.
    state.topicsConfig = {
      data: undefined,
      error: { statusCode: 404 },
      isError: true,
      isLoading: false,
    };
    state.query = loaded(topicExplanation({ run_id: "r1" }));
    renderPage();
    expect(screen.getByTestId("why-scope-measure")).toHaveTextContent(
      /^Measure Resolution rate$/,
    );
    expect(screen.getByTestId("why-scope-scope")).toHaveTextContent(
      /^Scope Refund status$/,
    );
    for (const id of [
      "why-scope-measure",
      "why-scope-scope",
      "why-scope-compare",
    ]) {
      const control = screen.getByTestId(id);
      expect(control.tagName).not.toBe("BUTTON");
      expect(control).not.toHaveAttribute("aria-haspopup");
      fireEvent.click(control);
    }
    expect(screen.queryByRole("menu")).toBeNull();
    expect(state.liveReads).toEqual([]);
    fireEvent.mouseOver(screen.getByTestId("why-scope-scope"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Topic · report sample$/,
    );
  });

  it("keeps a report sample's menus while Topics answers", () => {
    state.topicsConfig = LIVE_TOPICS;
    state.query = loaded(topicExplanation({ run_id: "r1" }));
    renderPage();
    for (const id of ["why-scope-measure", "why-scope-scope"]) {
      const control = screen.getByTestId(id);
      expect(control.tagName).toBe("BUTTON");
      expect(control).toHaveAttribute("aria-haspopup", "menu");
      expect(control).toBeEnabled();
    }
  });
});

describe("The verdict's action", () => {
  const action = () => screen.queryByTestId("why-verdict-action");
  const OPEN = "Open prompt";
  const TEMPLATE = "9a0b1c2d-0000-4000-8000-000000000007";
  // Prompts names the cause's template.
  const named = () => ({
    data: {
      id: "3f1c9a52-0000-4000-8000-000000000024",
      template_version: "v2.4",
      original_template: TEMPLATE,
    },
    isPending: false,
    isError: false,
  });

  it("is not a link until Prompts names the cause's template", () => {
    renderPage();
    const button = screen.getByRole("button", { name: OPEN });
    expect(button).toBeDisabled();
    expect(button).not.toHaveAttribute("href");
    expect(screen.queryByRole("link", { name: OPEN })).toBeNull();
    fireEvent.click(button);
    expect(screen.queryByText("prompts list")).toBeNull();
    expect(
      vi
        .mocked(trackEvent)
        .mock.calls.filter(([name]) => name === Events.whyActionClicked),
    ).toEqual([]);
    // The version Prompts is asked about is the cause's own.
    expect(state.promptVersionIds).toContain(
      "3f1c9a52-0000-4000-8000-000000000024",
    );
  });

  it("opens the cause's template, saying where it lands and the level without the change", async () => {
    state.promptVersion = named();
    renderPage();
    const link = screen.getByRole("link", { name: OPEN });
    expect(link).toHaveAttribute(
      "href",
      `/dashboard/workbench/create/${TEMPLATE}`,
    );
    expect(link).toHaveAttribute("data-action", "open_prompt");
    expect(countWords(link.textContent)).toBeLessThanOrEqual(3);
    // No version is named, so none is offered as the one to restore.
    expect(screen.queryByText(/restore/i)).toBeNull();
    fireEvent.mouseOver(link);
    // One look for a role over the whole page can take a second.
    const tip = await screen.findByRole("tooltip", {}, { timeout: 3000 });
    expect(tip).toHaveTextContent(
      "Opens the prompt in Prompts · without this change: 91%",
    );
    fireEvent.click(link);
    expect(screen.getByText(`prompt template ${TEMPLATE}`)).toBeInTheDocument();
  });

  it.each([
    ["fails", { data: undefined, isPending: false, isError: true }],
    [
      "names no template",
      { data: { original_template: "" }, isPending: false, isError: false },
    ],
  ])("shows no button when the read %s", (_label, read) => {
    state.promptVersion = read;
    renderPage();
    expect(action()).toBeNull();
    expect(screen.queryByRole("link", { name: OPEN })).toBeNull();
    expect(screen.queryByRole("button", { name: OPEN })).toBeNull();
  });

  it("offers it for a falling pass rate as the server saves it", () => {
    state.promptVersion = named();
    const base = explanation();
    state.query = loaded(
      explanation({
        request: {
          ...base.request,
          metric: { ...base.request.metric, output: "PASS_FAIL" },
        },
      }),
    );
    renderPage();
    expect(screen.getByRole("link", { name: OPEN })).toBeInTheDocument();
  });

  it("offers nothing for a falling score, which may be better low", () => {
    state.promptVersion = named();
    const base = explanation();
    state.query = loaded(
      explanation({
        request: {
          ...base.request,
          metric: { ...base.request.metric, output: "SCORE" },
        },
      }),
    );
    renderPage();
    expect(action()).toBeNull();
  });

  it("offers nothing for a falling pass rate whose verdict is reversed", () => {
    state.promptVersion = named();
    const base = explanation();
    state.query = loaded(
      explanation({
        request: {
          ...base.request,
          metric: {
            ...base.request.metric,
            output: "PASS_FAIL",
            reverse_output: true,
          },
        },
      }),
    );
    renderPage();
    expect(action()).toBeNull();
  });

  it("records the click with ids and fixed words only", () => {
    state.promptVersion = named();
    renderPage();
    fireEvent.click(screen.getByRole("link", { name: OPEN }));
    expect(
      vi
        .mocked(trackEvent)
        .mock.calls.filter(([name]) => name === Events.whyActionClicked),
    ).toEqual([
      [
        Events.whyActionClicked,
        {
          project_id: "p1",
          explanation_id: "e1",
          action: "open_prompt",
          verdict_kind: "cause",
        },
      ],
    ]);
  });

  it("has no button for normal ups and downs", () => {
    state.query = loaded(noiseExplanation());
    renderPage();
    // This run read no normal range, so the server's words stay.
    expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent(
      "Not a real change",
    );
    expect(action()).toBeNull();
  });

  it("keeps recording a release in the ⋯ menu when changes landed together", () => {
    state.query = loaded(overlapExplanation());
    renderPage();
    // As in the design, never the primary button: the replay is.
    expect(action()).toHaveTextContent("Test each change");
    expect(
      screen.queryByRole("button", { name: "Add release marker" }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Mark a change" }));
    expect(
      screen.getByRole("dialog", { name: "Mark a change" }),
    ).toBeInTheDocument();
  });

  it("shows only one primary button", () => {
    renderPage();
    expect(document.querySelectorAll(".MuiButton-contained")).toHaveLength(1);
  });

  it.each([
    [
      "a change in how it is measured",
      () => explanation({ result: { family: "measurement" } }),
      true,
    ],
    [
      "a change for the better",
      () =>
        explanation({
          result: {
            change: {
              ...explanation().result.change,
              onset: {
                ...explanation().result.change.onset,
                direction: "up",
                delta: 31,
              },
            },
          },
        }),
      true,
    ],
    [
      "a prompt version Prompts does not know",
      () =>
        explanation({
          result: {
            events: explanation().result.events.map((event) =>
              event.id === PROMPT_EVENT ? { ...event, ref: "" } : event,
            ),
          },
        }),
      false,
    ],
  ])("hides the actions not built yet (%s)", (_label, make, markable) => {
    state.query = loaded(make());
    renderPage();
    expect(action()).toBeNull();
    // Mark as expected is never the verdict's action: it is a button of its
    // own, for a change in how it is measured or a change for the better.
    expect(
      screen.queryAllByRole("button", { name: "Mark as expected" }),
    ).toHaveLength(markable ? 1 : 0);
  });

  // Changed with the replay request: as in the design, changes that landed
  // together get "Test each change", which asks the server for the replay.
  it("asks for the replay when changes landed together, and says why it cannot run yet", async () => {
    const post = vi.spyOn(axios, "post").mockRejectedValue({
      statusCode: 409,
      status: false,
      code: "replay_unavailable",
      result: {
        message: "Replays need Simulate to play back recorded tool replies.",
        estimate: { minutes: 3, credits: 40 },
      },
    });
    state.query = loaded(overlapExplanation());
    renderPage();
    expect(action()).toHaveTextContent("Test each change");
    expect(action()).toHaveAttribute("data-action", "replay");
    fireEvent.click(action());
    await waitFor(() =>
      expect(screen.getByTestId("why-replay-refused")).toBeInTheDocument(),
    );
    expect(post).toHaveBeenCalledWith(
      expect.stringContaining("/tracer/why/replay/"),
      { explanation_id: "e1", sample: 200 },
    );
    expect(action()).toBeDisabled();
    expect(enqueueAppSnackbar).toHaveBeenCalledWith(
      "Replays need Simulate to play back recorded tool replies. · 200 conversations · about 3 min · 40 credits",
      { variant: "info" },
    );
    expect(trackEvent).toHaveBeenCalledWith(
      Events.whyActionClicked,
      expect.objectContaining({ action: "replay" }),
    );
    post.mockRestore();
  });

  it("offers the replay when changes landed together, also on a rise", () => {
    const base = explanation().result.change;
    state.query = loaded(
      overlapExplanation({
        family: "measurement",
        change: { ...base, onset: { ...base.onset, delta: 31 } },
      }),
    );
    renderPage();
    expect(action()).toHaveTextContent("Test each change");
  });

  it("restores the release before an agent release that made it worse", () => {
    // The project's newest releases, which the button reads for a recorded
    // rollback: none yet. Other reads stay offline.
    const reads = (path) =>
      String(path).includes("/tracer/why/markers/")
        ? Promise.resolve({ data: { result: { markers: [] } } })
        : Promise.reject(new Error("offline"));
    const get = vi.spyOn(axios, "get").mockImplementation(reads);
    const base = explanation();
    state.query = loaded(
      explanation({
        result: {
          events: base.result.events.map((event) =>
            event.id === PROMPT_EVENT
              ? {
                  ...event,
                  kind: "agent",
                  label: "Agent 1.9",
                  origin: "from release markers",
                  metadata: { current: "Agent 1.9", previous: "Agent 1.8" },
                }
              : event,
          ),
        },
      }),
    );
    renderPage();
    expect(action()).toHaveAttribute("data-action", "rollback_release");
    expect(action()).toHaveTextContent("Restore Agent 1.8");
    fireEvent.click(action());
    expect(
      screen.getByRole("dialog", { name: "Restore Agent 1.8" }),
    ).toBeInTheDocument();
    expect(trackEvent).toHaveBeenCalledWith(
      Events.whyActionClicked,
      expect.objectContaining({ action: "rollback_release" }),
    );
    get.mockRestore();
  });

  it("offers no replay to a Viewer, since a replay spends credits", () => {
    state.query = loaded(overlapExplanation());
    renderPage(URL, { role: "workspace_viewer" });
    expect(action()).toBeNull();
  });
});

describe("Restore", () => {
  const TEMPLATE = "9a0b1c2d-0000-4000-8000-000000000007";
  const PLAN = {
    template_id: TEMPLATE,
    template_name: "Support",
    cause: {
      id: "3f1c9a52-0000-4000-8000-000000000024",
      version: "v2.4",
      is_default: true,
    },
    restore: {
      id: "9a8b7c6d-0000-4000-8000-000000000023",
      version: "v2.3",
      is_default: false,
    },
  };
  const action = () => screen.getByTestId("why-verdict-action");
  const openMenu = async () => {
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    return screen.findByRole("menu");
  };

  it("offers the version before the prompt as the one primary action", async () => {
    state.query = loaded(explanation({ prompt_restore: PLAN }));
    renderPage();
    expect(action()).toHaveTextContent(/^Restore v2\.3$/);
    expect(action()).toHaveAttribute("data-action", "restore_prompt");
    expect(screen.queryByRole("button", { name: "Open prompt" })).toBeNull();
    expect(document.querySelectorAll(".MuiButton-contained")).toHaveLength(1);
    // The prompt is still one click away, in Prompts.
    const menu = await openMenu();
    expect(
      within(menu).getByRole("menuitem", { name: "Open in Prompts" }),
    ).toHaveAttribute("href", `/dashboard/workbench/create/${TEMPLATE}`);
  });

  it("asks first, in its drawer, and Cancel changes nothing", () => {
    const post = vi.spyOn(axios, "post");
    try {
      state.query = loaded(explanation({ prompt_restore: PLAN }));
      renderPage();
      fireEvent.click(action());
      const drawer = screen.getByRole("dialog", { name: "Restore v2.3" });
      expect(
        within(drawer).getByText("Lands in Prompts › Support"),
      ).toBeInTheDocument();
      fireEvent.click(within(drawer).getByRole("button", { name: "Cancel" }));
      expect(post).not.toHaveBeenCalled();
    } finally {
      post.mockRestore();
    }
  });

  it("keeps Open prompt for those who cannot change Prompts", async () => {
    state.query = loaded(explanation({ prompt_restore: PLAN }));
    renderPage(URL, { role: "workspace_viewer" });
    expect(action()).toHaveTextContent(/^Open prompt$/);
    const menu = await openMenu();
    expect(
      within(menu).queryByRole("menuitem", { name: "Open in Prompts" }),
    ).toBeNull();
  });

  it("keeps Open prompt when the server offers no earlier version", async () => {
    state.query = loaded(explanation({ prompt_restore: null }));
    renderPage();
    expect(action()).toHaveTextContent(/^Open prompt$/);
    const menu = await openMenu();
    expect(
      within(menu).queryByRole("menuitem", { name: "Open in Prompts" }),
    ).toBeNull();
  });
});

describe("Save", () => {
  it("sits right of Share for a completed explanation", () => {
    renderPage();
    const share = screen.getByRole("button", { name: "Share" });
    const save = screen.getByRole("button", { name: "Save" });
    expect(
      share.compareDocumentPosition(save) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(save).toHaveAttribute("aria-pressed", "false");
    expect(save).toHaveClass("MuiButton-outlined");
  });

  it("reads Saved for an explanation already saved", () => {
    state.query = loaded(
      explanation({ saved_at: "2026-12-02T09:00:00+00:00" }),
    );
    renderPage();
    expect(screen.getByRole("button", { name: "Saved" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("starts as Save on the next explanation, though the last was saved as it left", async () => {
    function OpenNext() {
      const navigate = useNavigate();
      return (
        <button
          type="button"
          onClick={() => navigate("/dashboard/insights/p1/reports/why/e2")}
        >
          Open e2
        </button>
      );
    }
    let answer;
    vi.mocked(saveExplanation).mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    render(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={[URL]}>
            <OpenNext />
            <Routes>
              <Route
                path="/dashboard/insights/:observeId/reports/why/:explanationId"
                element={<WhyPage />}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(saveExplanation).toHaveBeenCalledWith("e1"));

    // The next one, already read and never saved, opens before the save
    // of the last one answers.
    state.query = loaded(explanation({ id: "e2" }));
    fireEvent.click(screen.getByRole("button", { name: "Open e2" }));
    await act(async () => {
      answer({ id: "e1", saved_at: "2026-12-02T09:00:00+00:00" });
    });
    const save = screen.getByTestId("why-save");
    expect(save).toHaveTextContent(/^Save$/);
    expect(save).toHaveAttribute("aria-pressed", "false");
    expect(save).toBeEnabled();
    // Nothing is said about the last one over this one.
    expect(enqueueAppSnackbar).not.toHaveBeenCalledWith(
      expect.stringMatching(/^Saved to/),
      expect.anything(),
    );
  });
});

describe("How we work this out", () => {
  it("opens from the page's menu with the numbered steps and the words for how sure", () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(
      screen.getByRole("menuitem", { name: "How we work this out" }),
    );
    const dialog = screen.getByRole("dialog", { name: "How we work this out" });
    // The checks every explanation runs, in the order it runs them. The
    // start names the release time too, where a comparison around a
    // release splits, and the later steps count from that start with no
    // fixed end, so each holds for a change found in the series and for
    // such a comparison.
    expect(
      within(dialog)
        .getAllByRole("listitem")
        .map((step) => step.textContent),
    ).toEqual([
      "When it started: the number's first move, or the release time.",
      // The window the run reads changes in: 3 days before the start to
      // the end of its hour or day, as the design's "to 1 day after".
      "What changed: changes from 3 days before to just after it started.",
      "Timing fits: the change landed before it started.",
      "Same days: sessions with the change against those without.",
      // The design's steps the page now runs: re-scoring old sessions when
      // the eval itself changed (the ⋯ menu's "Re-score with v4"), and new
      // kinds of request split from the rest over every topic.
      "Eval or agent: re-score old sessions; if they move, the eval changed.",
      "Different requests: over every topic, new kinds split from the rest.",
      // The split by the attribute the change sits most unevenly across.
      "Where: the group of sessions it moved most unevenly in.",
    ]);
    // Each "how sure" word with what it means.
    expect(
      [...within(dialog).getByTestId("why-method-confidence").children].map(
        (row) => row.textContent,
      ),
    ).toEqual([
      "Very likely · Timing fits and the same days clearly separate.",
      "Likely · A weaker gap, unlike groups, or sources not connected.",
      "Only timing so far · No same-days comparison yet.",
      "Can't separate yet · Changes landed together.",
    ]);
  });

  it("keeps its title and every line within the word budget", () => {
    expect(countWords(METHOD_TITLE)).toBeLessThanOrEqual(6);
    for (const step of METHOD_STEPS) {
      expect(countWords(step)).toBeLessThanOrEqual(12);
    }
    for (const { text } of CONFIDENCE_MEANING) {
      expect(countWords(text)).toBeLessThanOrEqual(12);
    }
  });
});

describe("Mark as expected", () => {
  const METRIC_ID = "7d9f3c1e-0000-4000-8000-000000000001";
  const markButton = () =>
    screen.queryByRole("button", { name: "Mark as expected" });
  function noteOnChart() {
    const { annotations } = state.apex.at(-1).options;
    return annotations.xaxis.filter(
      (a) => a.label?.text === "Marked as expected",
    );
  }
  // The same drop, read the other way: the number went up, which is better.
  const goodNews = (extra = {}) => {
    const base = explanation().result;
    return explanation({
      ...extra,
      result: {
        change: {
          ...base.change,
          onset: { ...base.change.onset, direction: "up", delta: 12 },
        },
      },
    });
  };

  it("is not offered for a change for the worse in the agent, yet a saved mark still shows on the chart", () => {
    // Marked while the page offered it: the chart keeps saying so.
    state.query = loaded(explanation({ marked_expected: true }));
    renderPage();
    expect(markButton()).toBeNull();
    expect(noteOnChart()).toHaveLength(1);
    // Not marked: no note.
    state.query = loaded(explanation());
    cleanup();
    renderPage();
    expect(noteOnChart()).toEqual([]);
  });

  it("is offered for good news, within three words", () => {
    state.query = loaded(goodNews());
    renderPage();
    expect(markButton()).toBeEnabled();
    expect(countWords(markButton().textContent)).toBeLessThanOrEqual(3);
  });

  it("is offered when the eval itself changed, even for a drop", () => {
    state.query = loaded(explanation({ result: { family: "measurement" } }));
    renderPage();
    expect(markButton()).toBeEnabled();
  });

  it("is not offered when the snapshot names no change", () => {
    state.query = loaded(
      explanation({
        result: { family: "measurement", cause_event_id: null, waterfall: [] },
      }),
    );
    renderPage();
    expect(markButton()).toBeNull();
  });

  it("marks the change, then shows a disabled Marked and the note on the chart", async () => {
    vi.mocked(markExpected).mockResolvedValue({ id: "m1", kind: "expected" });
    state.query = loaded(goodNews());
    renderPage();
    fireEvent.click(markButton());
    expect(markExpected).toHaveBeenCalledWith("e1");
    const marked = await screen.findByRole("button", { name: "Marked" });
    expect(marked).toBeDisabled();
    expect(markButton()).toBeNull();
    // Good news on an eval from an agent change: no alert skips it and only
    // this page's chart notes it, so the toast says no more.
    expect(enqueueAppSnackbar).toHaveBeenCalledWith(
      "Marked as expected. The chart now notes this change as expected.",
      { variant: "success" },
    );
    const [note] = noteOnChart();
    expect(note.x).toBe(Date.parse("2026-11-24T22:00:00+00:00"));
    // The saved read is refreshed, so coming back shows it marked.
    expect(state.query.refetch).toHaveBeenCalledTimes(1);
  });

  it("reads a change marked before as Marked", () => {
    state.query = loaded(goodNews({ marked_expected: true }));
    renderPage();
    expect(screen.getByRole("button", { name: "Marked" })).toBeDisabled();
    expect(markButton()).toBeNull();
    expect(noteOnChart()).toHaveLength(1);
  });

  it("says why when marking fails, and leaves the button to try again", async () => {
    const reason = "This explanation names no change to mark.";
    // The app's axios rejects with the error body and its status.
    vi.mocked(markExpected).mockRejectedValue({
      statusCode: 400,
      status: false,
      result: reason,
      message: reason,
    });
    state.query = loaded(goodNews());
    renderPage();
    fireEvent.click(markButton());
    await waitFor(() =>
      expect(enqueueAppSnackbar).toHaveBeenCalledWith(reason, {
        variant: "error",
      }),
    );
    await waitFor(() => expect(markButton()).toBeEnabled());
    expect(screen.queryByRole("button", { name: "Marked" })).toBeNull();
    expect(noteOnChart()).toEqual([]);
  });

  it("draws the measured eval's new version as a labelled break", () => {
    // Saved over the whole chart: Nov 23 is in the chart but days before
    // the changes the run searched, so no event names it.
    state.query = loaded(
      explanation({
        result: {
          eval_breaks: {
            config_id: METRIC_ID,
            points: [{ at: "2026-11-23T06:00:00+00:00", version: 4 }],
          },
        },
      }),
    );
    renderPage();
    const { annotations } = state.apex.at(-1).options;
    const labels = annotations.xaxis.map((a) => a.label?.text);
    expect(annotations.xaxis.find((a) => a.label?.text === "Eval v4")?.x).toBe(
      Date.parse("2026-11-23T06:00:00+00:00"),
    );
    expect(labels).not.toContain("Eval settings");
  });
});

describe("Events", () => {
  it("records one view and each chip opened, with ids and fixed words only", () => {
    const { rerender } = renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Prompts, Cause" }));
    rerender(pageTree());
    const calls = vi.mocked(trackEvent).mock.calls;
    expect(
      calls.filter(([name]) => name === Events.whyExplainerViewed),
    ).toEqual([
      [
        Events.whyExplainerViewed,
        {
          project_id: "p1",
          explanation_id: "e1",
          verdict_kind: "cause",
          family: "agent",
          confidence: "likely",
        },
      ],
    ]);
    expect(calls.filter(([name]) => name === Events.whyChipOpened)).toEqual([
      [
        Events.whyChipOpened,
        {
          project_id: "p1",
          explanation_id: "e1",
          source: "prompt",
          state: "cause",
        },
      ],
    ]);
    // No session text: not the question, the headline, a label or an id of
    // a change (which carries the version and the model).
    const sent = JSON.stringify(calls.map(([, properties]) => properties));
    for (const text of [
      "Task completion",
      "Prompt v2.4",
      "30.2 of 31",
      "claude-haiku",
      PROMPT_EVENT,
      "caused almost all",
    ]) {
      expect(sent).not.toContain(text);
    }
  });

  it("records no view while the explanation is still being built", () => {
    state.query = loaded(explanation({ status: "running" }));
    renderPage();
    expect(trackEvent).not.toHaveBeenCalled();
  });
});

describe("States", () => {
  it.each([
    [
      "loading",
      () =>
        screen.getByRole("progressbar", { name: "Loading the explanation" }),
    ],
    ["error", () => screen.getByText("Could not load this explanation")],
    ["empty", () => screen.getByText("Nothing to explain")],
    ["notfound", () => screen.getByTestId("why-not-found")],
  ])(
    "previews the %s state with ?state=, without reading the API",
    (preview, find) => {
      renderPage(`${URL}?state=${preview}`);
      expect(find()).toBeInTheDocument();
      expect(state.fetches).toBe(0);
      expect(
        screen.queryByRole("list", { name: "Sources checked" }),
      ).toBeNull();
    },
  );

  it("shows the loader while the explanation is still being read", () => {
    state.query = {
      data: undefined,
      error: null,
      isError: false,
      isPending: true,
      refetch: vi.fn(),
    };
    renderPage();
    expect(
      screen.getByRole("progressbar", { name: "Loading the explanation" }),
    ).toBeInTheDocument();
    expect(state.fetches).toBeGreaterThan(0);
    expect(screen.queryByText("Nothing to explain")).toBeNull();
    expect(screen.queryByRole("list", { name: "Sources checked" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Share" })).toBeNull();
    expect(trackEvent).not.toHaveBeenCalled();
    // Nothing names a question or a subject it does not know yet.
    expect(screen.getByTestId("why-title-loading")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { level: 2 })).toBeNull();
    expect(screen.queryByText("Why did this number change?")).toBeNull();
    expect(crumbs()).toEqual(["Insights", ""]);
    expect(screen.getByTestId("why-crumb-loading")).toBeInTheDocument();
  });

  const reading = () => ({
    data: undefined,
    error: null,
    isError: false,
    isPending: true,
    refetch: vi.fn(),
  });

  it("names, while it loads, only what the link that opened it said", () => {
    state.query = reading();
    renderPage({
      pathname: URL,
      state: {
        from: "weekly-changes",
        subject: { topic: true, name: "Refund status", lens: "want" },
      },
    });
    // The first crumb is where it was opened from, so it never changes.
    expect(crumbs()).toEqual(["What changed", "Refund status"]);
    expect(screen.queryByText("Insights")).toBeNull();
    expect(screen.queryByTestId("why-crumb-loading")).toBeNull();
    // The page never guesses whether the number dropped or rose.
    expect(screen.getByTestId("why-title-loading")).toBeInTheDocument();
    expect(screen.queryByText("Why did this number change?")).toBeNull();
    expect(screen.queryByText(/drop|rise/)).toBeNull();
  });

  it("keeps the first crumb it opened with once the explanation is read", () => {
    const opened = { pathname: URL, state: { from: "weekly-changes" } };
    state.query = reading();
    const { rerender } = renderPage(opened);
    expect(crumbs()[0]).toBe("What changed");
    expect(screen.getByTestId("why-crumb-loading")).toBeInTheDocument();
    state.query = loaded(explanation());
    rerender(pageTree(opened));
    expect(crumbs()).toEqual(["What changed", "Task completion"]);
  });

  it("shows the crumbs and the loader, reads nothing and stays off the 404, while the flag is pending", () => {
    state.flag = { enabled: false, ready: false };
    renderPage({ pathname: URL, state: { from: "ask" } });
    expect(
      screen.getByRole("progressbar", { name: "Loading" }),
    ).toBeInTheDocument();
    expect(crumbs()[0]).toBe("Ask");
    expect(screen.getByTestId("why-crumb-loading")).toBeInTheDocument();
    expect(state.fetches).toBe(0);
    expect(screen.queryByText("not found page")).toBeNull();
    expect(screen.queryByRole("list", { name: "Sources checked" })).toBeNull();
  });

  it("reads the API for a ?state= value it does not preview", () => {
    renderPage(`${URL}?state=foo`);
    expect(state.fetches).toBeGreaterThan(0);
    expect(strip()).toBeInTheDocument();
  });

  it("shows the run's progress while it works", () => {
    state.query = loaded(
      explanation({ status: "running", progress: { step: 3, steps: 7 } }),
    );
    renderPage();
    expect(
      screen.getByRole("progressbar", {
        name: "Working out why it changed, step 3 of 7",
      }),
    ).toBeInTheDocument();
  });

  it("offers a retry when a read fails while the run is still working", () => {
    state.query = failed(500, explanation({ status: "running" }));
    renderPage();
    expect(screen.queryByRole("progressbar")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(state.query.refetch).toHaveBeenCalledTimes(1);
  });

  it("shows the run's own words when it failed", () => {
    state.query = loaded(
      explanation({
        status: "failed",
        error: "The analytics store is not reachable.",
      }),
    );
    renderPage();
    expect(
      screen.getByText("Could not explain this change"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("The analytics store is not reachable."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "License settings" })).toBeNull();
  });

  it("leads a run refused for its licence to the License settings", () => {
    state.query = loaded(
      explanation({
        status: "failed",
        error: "Insights is not in this license.",
        error_code: "license",
      }),
    );
    renderPage();
    expect(
      screen.getByRole("link", { name: "License settings" }),
    ).toHaveAttribute("href", "/dashboard/settings/ee-licenses");
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("has no License settings to offer on the hosted app", () => {
    state.deployment = { isCloud: true };
    state.query = loaded(
      explanation({ status: "failed", error_code: "license" }),
    );
    renderPage();
    expect(screen.queryByRole("link", { name: "License settings" })).toBeNull();
  });

  it("offers a retry for a failed read, and none for a missing explanation", () => {
    state.query = failed(500);
    const { unmount } = renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(state.query.refetch).toHaveBeenCalledTimes(1);
    unmount();

    state.query = failed(404);
    renderPage();
    expect(
      screen.getByText("This explanation is not in this project"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it.each([404, 403])(
    "shows a missing explanation (%s) as a dashed panel naming the project, with a way to Changes",
    (code) => {
      state.query = failed(code);
      render(
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={[URL]}>
            <Routes>
              <Route
                path="/dashboard/insights/:observeId"
                element={
                  <Outlet context={{ project: { name: "Acme support" } }} />
                }
              >
                <Route
                  path="reports/why/:explanationId"
                  element={<WhyPage />}
                />
              </Route>
            </Routes>
          </MemoryRouter>
        </ThemeProvider>,
      );
      const panel = screen.getByTestId("why-not-found");
      expect(panel).toHaveStyle({ borderStyle: "dashed" });
      expect(
        within(panel).getByText("This explanation is not in Acme support"),
      ).toBeInTheDocument();
      expect(
        within(panel).getByRole("link", { name: "See what changed" }),
      ).toHaveAttribute("href", "/dashboard/insights/p1/reports/why");
      expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
      // The design's title, its one line, and its button (whypage.js
      // 2309-2318).
      expect(
        within(panel).getByText(
          "It may belong to another project, or the sample data no longer has it.",
        ),
      ).toBeInTheDocument();
      // Not one of the generic error states.
      expect(
        screen.queryByText(/doesn't exist or you don't have access/),
      ).toBeNull();
    },
  );

  it.each([400, 401])("offers no retry for a read refused with %s", (code) => {
    state.query = failed(code);
    renderPage();
    expect(
      screen.getByText("Could not load this explanation"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("names the licence for a read refused with 402", () => {
    state.query = failed(402);
    renderPage();
    expect(
      screen.getByText(
        "Insights is not in your organization's plan or license",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(
      screen.getByRole("link", { name: "License settings" }),
    ).toBeInTheDocument();
  });

  it.each([
    [403, () => screen.getByTestId("why-not-found")],
    [404, () => screen.getByTestId("why-not-found")],
    [
      402,
      () =>
        screen.getByText(
          "Insights is not in your organization's plan or license",
        ),
    ],
  ])(
    "drops an answer read before once a refetch is refused with %s",
    (code, find) => {
      state.query = failed(code, explanation());
      renderPage();
      expect(find()).toBeInTheDocument();
      expect(
        screen.queryByRole("list", { name: "Sources checked" }),
      ).toBeNull();
      expect(screen.queryByRole("button", { name: "Share" })).toBeNull();
      // The title no longer asks that answer's question.
      expect(
        screen.queryByRole("heading", {
          name: "Why did Task completion drop from 92% to 61%?",
        }),
      ).toBeNull();
      // Nor is it counted as a view of the answer.
      const views = vi
        .mocked(trackEvent)
        .mock.calls.filter(([name]) => name === Events.whyExplainerViewed);
      expect(views).toEqual([]);
    },
  );

  it("shows the empty state for a completed run that saved nothing", () => {
    state.query = loaded({ ...explanation(), result: {} });
    renderPage();
    expect(screen.getByText("Nothing to explain")).toBeInTheDocument();
  });

  it("shows the empty state, not a loader, for a read that returned nothing", () => {
    state.query = loaded(null);
    renderPage();
    expect(screen.getByText("Nothing to explain")).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  it("moves a link with another project to the explanation's own project", () => {
    renderPage("/dashboard/insights/p2/reports/why/e1");
    expect(screen.getByRole("link", { name: "What changed" })).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/reports/why",
    );
    const views = vi
      .mocked(trackEvent)
      .mock.calls.filter(([name]) => name === Events.whyExplainerViewed);
    expect(views).toHaveLength(1);
    expect(views[0][1].project_id).toBe("p1");
  });

  it("sends the page to the 404 when the flag is off", () => {
    setWhyExplainerOverride(false);
    state.query = loaded(
      explanation({
        marked_expected: true,
        result: { family: "measurement" },
      }),
    );
    renderPage();
    expect(screen.getByText("not found page")).toBeInTheDocument();
    expect(state.fetches).toBe(0);
    expect(screen.queryByRole("button", { name: /Mark/ })).toBeNull();
    expect(state.apex).toEqual([]);
  });
});

describe("Share", () => {
  const SESSION = "SESSION-TEXT refund for order 4411";

  it("copies a three-line summary with the page's link", async () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Share" }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Summary copied", {
        variant: "success",
      }),
    );
    const [text] = vi.mocked(copyToClipboard).mock.calls[0];
    const lines = text.split("\n");
    expect(lines).toHaveLength(3);
    // The question as the page titles it, and its verdict sentence as
    // saved, with how sure.
    expect(lines[0]).toBe("Why did Task completion drop from 92% to 61%?");
    expect(lines[1]).toBe(
      "Prompt v2.4 caused almost all of the drop: it landed Nov 24, 22:10 UTC. Likely.",
    );
    expect(lines[2]).toMatch(/\/dashboard\/insights\/p1\/reports\/why\/e1$/);
  });

  it("copies no session text", async () => {
    state.query = loaded(
      explanation({
        result: {
          example_pair: {
            before: { label: "a", turns: [{ role: "user", text: SESSION }] },
            after: { label: "b", turns: [{ role: "agent", text: SESSION }] },
          },
        },
      }),
    );
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Share" }));
    await waitFor(() => expect(copyToClipboard).toHaveBeenCalledTimes(1));
    expect(vi.mocked(copyToClipboard).mock.calls[0][0]).not.toContain(
      "SESSION-TEXT",
    );
  });

  it("says when the summary could not be copied", async () => {
    vi.mocked(copyToClipboard).mockResolvedValue(false);
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Share" }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Could not copy the summary",
        { variant: "error" },
      ),
    );
  });

  it("is not offered before the explanation has an answer", () => {
    state.query = loaded(explanation({ status: "running" }));
    renderPage();
    expect(screen.queryByRole("button", { name: "Share" })).toBeNull();
  });
});

describe("A strip chip's way to its change", () => {
  it("jumps to the change's row under the waterfall on a double click", () => {
    state.query = loaded(breakdownExplanation());
    renderPage();
    const row = screen
      .getAllByTestId("why-cause-row")
      .find((item) => item.getAttribute("data-event") === PROMPT_EVENT);
    expect(row).not.toHaveAttribute("data-open");
    const chip = chipOf("prompt");
    fireEvent.click(chip);
    fireEvent.click(chip);
    fireEvent.doubleClick(chip);
    // The popover the clicks opened gives way to the row, which opens and
    // is highlighted.
    expect(screen.queryByTestId("why-chip-popover")).toBeNull();
    expect(row).toHaveAttribute("data-open", "true");
    expect(row).toHaveAttribute("data-flash", "true");
    expect(within(row).getByTestId("why-cause-name")).toHaveFocus();
  });

  it("jumps there when the double click's second click lands on the open popover's backdrop", () => {
    state.query = loaded(breakdownExplanation());
    renderPage();
    const row = screen
      .getAllByTestId("why-cause-row")
      .find((item) => item.getAttribute("data-event") === PROMPT_EVENT);
    fireEvent.click(chipOf("prompt"));
    expect(screen.getByTestId("why-chip-popover")).toBeInTheDocument();
    // In a browser the popover's backdrop covers the chip, so the second
    // click of a double click is the backdrop's (a click with detail 2).
    const backdrop = document.querySelector(".MuiModal-backdrop");
    fireEvent.click(backdrop, { detail: 2, clientX: 0, clientY: 0 });
    expect(screen.queryByTestId("why-chip-popover")).toBeNull();
    expect(row).toHaveAttribute("data-open", "true");
  });

  it("gives the keyboard the same jump from the popover", () => {
    state.query = loaded(breakdownExplanation());
    renderPage();
    const row = screen
      .getAllByTestId("why-cause-row")
      .find((item) => item.getAttribute("data-event") === PROMPT_EVENT);
    fireEvent.click(chipOf("prompt"));
    fireEvent.click(screen.getByRole("button", { name: "Show its row" }));
    expect(screen.queryByTestId("why-chip-popover")).toBeNull();
    expect(row).toHaveAttribute("data-open", "true");
    expect(within(row).getByTestId("why-cause-name")).toHaveFocus();
  });

  it("closes on a single click outside, jumping nowhere", () => {
    state.query = loaded(breakdownExplanation());
    renderPage();
    const row = screen
      .getAllByTestId("why-cause-row")
      .find((item) => item.getAttribute("data-event") === PROMPT_EVENT);
    fireEvent.click(chipOf("prompt"));
    fireEvent.click(document.querySelector(".MuiModal-backdrop"), {
      detail: 1,
    });
    expect(screen.queryByTestId("why-chip-popover")).toBeNull();
    expect(row).not.toHaveAttribute("data-open");
  });

  it("opens the prompt version in Prompts from its popover", () => {
    state.promptVersion = {
      data: {
        id: "3f1c9a52-0000-4000-8000-000000000024",
        template_version: "v2.4",
        original_template: "9a0b1c2d-0000-4000-8000-000000000007",
      },
      isPending: false,
      isError: false,
    };
    renderPage();
    fireEvent.click(chipOf("prompt"));
    const popover = screen.getByTestId("why-chip-popover");
    const open = within(popover).getByRole("link", { name: "Open in Prompts" });
    expect(open).toHaveAttribute(
      "href",
      "/dashboard/workbench/create/9a0b1c2d-0000-4000-8000-000000000007",
    );
    fireEvent.click(open);
    expect(
      screen.getByText("prompt template 9a0b1c2d-0000-4000-8000-000000000007"),
    ).toBeInTheDocument();
  });

  // As the design's lanes link: a model change is read from the spans
  // Tracing lists.
  it("opens a model change in Tracing", () => {
    renderPage();
    fireEvent.click(chipOf("model"));
    const popover = screen.getByTestId("why-chip-popover");
    expect(
      within(popover).getByRole("link", { name: "Open in Tracing" }),
    ).toHaveAttribute("href", "/dashboard/observe/p1/llm-tracing");
  });

  it("opens a release's notes where its marker links them", () => {
    const base = explanation().result;
    const release = {
      ...AGENT_AFTER_EVENT,
      metadata: { url: "https://ci.example.com/releases/42", commit: "abc" },
    };
    state.query = loaded(
      explanation({
        result: {
          events: [...base.events, release],
          sources: base.sources.map((row) =>
            row.source === "agent" ? AGENT_AFTER_SOURCE : row,
          ),
        },
      }),
    );
    renderPage();
    fireEvent.click(chipOf("agent"));
    const popover = screen.getByTestId("why-chip-popover");
    const notes = within(popover).getByRole("link", {
      name: "Open release notes",
    });
    expect(notes).toHaveAttribute("href", "https://ci.example.com/releases/42");
    expect(notes).toHaveAttribute("target", "_blank");
    expect(notes).toHaveAttribute("rel", "noopener noreferrer");
  });

  it("shows what a release shipped in its chip's popover: its notes and tools", () => {
    const base = explanation().result;
    const release = {
      ...AGENT_AFTER_EVENT,
      metadata: {
        summary: "New dependency resolver.",
        tools_added: "code_search",
        tools_removed: "docs_lookup",
      },
    };
    state.query = loaded(
      explanation({
        result: {
          events: [...base.events, release],
          sources: base.sources.map((row) =>
            row.source === "agent" ? AGENT_AFTER_SOURCE : row,
          ),
        },
      }),
    );
    renderPage();
    fireEvent.click(chipOf("agent"));
    const popover = screen.getByTestId("why-chip-popover");
    // The summary reads as prose, with no key name before it.
    const releaseNotesShown = within(popover).getByTestId("why-release-notes");
    expect(releaseNotesShown).toHaveTextContent("New dependency resolver.");
    expect(releaseNotesShown).not.toHaveTextContent("summary");
    const tools = within(popover).getByRole("list", { name: "Tools changed" });
    expect(
      within(tools)
        .getAllByRole("listitem")
        .map((chip) => chip.textContent),
    ).toEqual(["− docs_lookup", "+ code_search"]);
  });

  it("offers no link to a change for a lane with none, only where to connect it", () => {
    renderPage();
    fireEvent.click(chipOf("kb"));
    const popover = screen.getByTestId("why-chip-popover");
    expect(within(popover).getAllByRole("link")).toEqual([
      within(popover).getByRole("link", { name: "Connect in Knowledge base" }),
    ]);
  });
});

describe("Revert eval", () => {
  const EVAL_EVENT = "eval:c1:v4";
  // The eval itself changed how the number is measured: Tone v4 replaced
  // its one earlier version.
  const evalChanged = () => {
    const base = explanation().result;
    return explanation({
      family: "measurement",
      result: {
        family: "measurement",
        events: [
          ...base.events,
          {
            id: EVAL_EVENT,
            kind: "eval",
            at: "2026-11-24T21:00:00+00:00",
            label: "Tone v4",
            ramp: null,
            origin: "from Evals",
            ref: "c1:v4",
            diff: {
              config_id: "c1",
              old_version_id: "v3-id",
              new_version_id: "v4-id",
              version: 4,
            },
          },
        ],
        verdict: {
          kind: "eval_changed",
          headline: "Eval changed: Tone v4",
          sentence: "Tone v4 landed Nov 24, 21:00 UTC.",
        },
        cause_event_id: EVAL_EVENT,
      },
    });
  };

  it("goes back to the earlier version from the ⋯ menu, saying where it lands", async () => {
    const post = vi.spyOn(axios, "post").mockResolvedValue({
      data: {
        result: { eval_config_id: "c1", version: "v3", lands: "Evals › Tone" },
      },
    });
    try {
      state.query = loaded(evalChanged());
      renderPage();
      fireEvent.click(screen.getByRole("button", { name: "More actions" }));
      fireEvent.click(screen.getByRole("menuitem", { name: "Revert eval" }));
      const dialog = screen.getByRole("dialog", { name: "Revert Tone?" });
      expect(dialog).toHaveTextContent(
        "Lands in Evals › Tone. Scoring goes back to the earlier version from now on. Past scores stay as they are.",
      );
      fireEvent.click(within(dialog).getByRole("button", { name: "Revert" }));
      await waitFor(() =>
        expect(post).toHaveBeenCalledWith("/tracer/why/actions/revert-eval/", {
          explanation_id: "e1",
          confirm: true,
        }),
      );
      await waitFor(() =>
        expect(enqueueAppSnackbar).toHaveBeenCalledWith(
          "Scoring went back to v3 in Evals › Tone. Past scores stay as they are.",
          { variant: "success" },
        ),
      );
    } finally {
      post.mockRestore();
    }
  });

  it("toggles a finished re-score's ruler from the ⋯ menu, as the design's re-score item", () => {
    // Tone v4 re-scored the same traces: 91% under v3, 79% under v4.
    const rescored = {
      ...evalChanged(),
      rescore: {
        id: "r1",
        status: "completed",
        error: "",
        unit: "traces",
        old: { label: "Tone v3", version: 3 },
        new: { label: "Tone v4", version: 4 },
        rows: { before: 200, after: 200 },
        answered: 400,
        scores: {
          before: { old: 91, new: 79, n: 200 },
          after: { old: 91, new: 79, n: 200 },
        },
        days: [
          { t: "2026-11-24T00:00:00+00:00", old: 91, new: 79, n: 120 },
          { t: "2026-11-25T00:00:00+00:00", old: 91, new: 79, n: 130 },
        ],
        split: { eval: -12, rows: 0, reported: -12 },
      },
    };
    state.query = loaded(rescored);
    renderPage();
    const legend = () => screen.getByTestId("why-rulers-legend");
    expect(legend()).toHaveTextContent("Tone v4 (re-scored) 79%");
    const item = () =>
      screen.getByRole("menuitemcheckbox", { name: "Re-score with v4" });
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    // The re-scored ruler is drawn, so the item is checked; picking it goes
    // back to the original scores instead of starting another re-score.
    expect(item()).toHaveAttribute("aria-checked", "true");
    fireEvent.click(item());
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Showing the original scores again.",
      { variant: "info" },
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(legend()).toHaveTextContent("Tone v4 79%");
    expect(legend()).not.toHaveTextContent("(re-scored)");
    // Picking it again draws the re-scored ruler again.
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(item()).toHaveAttribute("aria-checked", "false");
    fireEvent.click(item());
    expect(legend()).toHaveTextContent("Tone v4 (re-scored) 79%");
  });

  it("names the version it goes back to when the change says which", () => {
    const named = evalChanged();
    const tone = named.result.events.find((event) => event.id === EVAL_EVENT);
    tone.diff = { ...tone.diff, old_version: 3 };
    state.query = loaded(named);
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(
      screen.getByRole("menuitem", { name: "Revert to v3" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Revert eval" })).toBeNull();
  });

  it("is not offered for a change the eval did not make, or to a Viewer", async () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(screen.queryByRole("menuitem", { name: "Revert eval" })).toBeNull();
    cleanup();
    state.query = loaded(evalChanged());
    renderPage(URL, { role: "workspace_viewer" });
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(screen.queryByRole("menuitem", { name: "Revert eval" })).toBeNull();
  });
});

describe("A group comparison", () => {
  // Spanish sessions against English ones over the same days, as the
  // engine saves one (groups.read): the onset is only the window's first
  // point, and the model mix carries most of the gap.
  const grouped = () => {
    const base = explanation();
    const first = base.result.series.points[0].t;
    const english = base.result.series.points.map((point) => ({
      ...point,
      value: 92,
    }));
    return explanation({
      request: {
        ...base.request,
        compare: { mode: "groups" },
        split: { key: "attr:language", a: "Spanish", b: "English" },
      },
      result: {
        cause_event_id: null,
        verdict: {
          kind: "cause",
          headline: "Not the prompt. Spanish on Model m-new · 28 of 31 points",
          sentence: "Not the prompt. Most Spanish sessions ran Model m-new.",
        },
        series: {
          ...base.result.series,
          reference: { label: "English", level: 92, points: english },
        },
        change: {
          ...base.result.change,
          onset: { t: first, direction: "down", delta: -31, p: 0.0001 },
          segments: [
            { start: first, end: first, mean: 92, n: 1200, group: "b" },
            { start: first, end: first, mean: 61, n: 494, group: "a" },
          ],
          groups: {
            key: "attr:language",
            p: 0.0001,
            buckets: null,
            a: { value: "Spanish", level: 61, n: 494 },
            b: { value: "English", level: 92, n: 1200 },
          },
        },
        waterfall: [
          { kind: "anchor", label: "English", value: 92, group: "b" },
          {
            kind: "step",
            label: "Model m-new",
            d: -28,
            event_id: null,
            source: "model",
          },
          { kind: "rest", label: "Not explained", d: -3, leads: null },
          { kind: "anchor", label: "Spanish", value: 61, group: "a" },
        ],
      },
    });
  };

  it("reads as one group against the other, never before and after", () => {
    state.query = loaded(grouped());
    renderPage();
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: "Why is Task completion lower on Spanish than on English?",
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Compare Spanish vs English" }),
    ).toBeInTheDocument();
    // The waterfall's ends are the groups, with the shared days under each.
    const waterfall = screen.getByTestId("why-waterfall");
    expect(within(waterfall).getByText("English")).toBeInTheDocument();
    expect(within(waterfall).getByText("Spanish")).toBeInTheDocument();
    expect(within(waterfall).queryByText("Before")).toBeNull();
    expect(within(waterfall).queryByText("After")).toBeNull();
    // The other group is the chart's reference line, from its own points,
    // and the main line is the group asked about.
    const drawsEnglish = (props) =>
      (props.series ?? []).some((line) => line.name === "English");
    const fork = [...state.apex].reverse().find(drawsEnglish);
    const reference = fork.series.find((line) => line.name === "English");
    expect(reference.data.every((point) => point.y === 92)).toBe(true);
    expect(fork.series[0].name).toBe("Spanish");
    // The window's first point is no change: no dashed onset line on it.
    const { xaxis } = fork.options.annotations;
    expect(xaxis.filter((line) => !line.x2)).toEqual([]);
  });
});
