import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import * as apiSurface from "src/api/contracts/api-surface";
import { handleError } from "src/utils/queryErrorHandler";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useParams,
} from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { paths } from "src/routes/paths";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";

const state = vi.hoisted(() => ({
  licensed: true,
  role: "workspace_member",
  deployment: { isCloud: false },
}));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({
    allowed: state.licensed,
    reasonCode: null,
    isLoading: false,
    isError: false,
  }),
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: state.role }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => state.deployment,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

import axios from "src/utils/axios";
import { enqueueSnackbar } from "notistack";
import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import {
  ALL_CHANGES_DAYS,
  allChangesWindow,
  recentChangeKeys,
} from "../whatChanged";
import { countWords, formatWhen, whyKeys, windowText } from "../whyApi";
import { GROUP_TITLE, noChangesTitle, whyListKeys } from "../whyList";
import WhyListPage from "../WhyListPage";

const theme = createTheme({ palette: palette("light") });
const PATH = "/tracer/why/explanations/";
const EVENTS_PATH = "/tracer/why/events/";
const DETAIL = /^\/tracer\/why\/explanations\/([^/]+)\/$/;
const URL = paths.dashboard.insightsHub.whyList("p1");
const DAY_MS = 24 * 3600 * 1000;
// The clock in every test, on a full hour: the week runs from Nov 24,
// 10:00, so the explanations below moved this week.
const NOW = Date.parse("2026-12-01T10:00:00Z");

const row = (overrides = {}) => ({
  id: "e1",
  project_id: "p1",
  status: "completed",
  stage: "done",
  metric: { type: "system_metric", id: "error_rate" },
  label: "error rate",
  window: {},
  headline: "Prompt v2.4 · 30 of 31 points",
  family: "agent",
  confidence: "likely",
  truth_status: "still_true",
  truth_checked_at: null,
  recovered_at: null,
  snapshot_at: "2026-12-02T00:00:00+00:00",
  created_at: "2026-12-01T23:50:00+00:00",
  ...overrides,
});

// Two error-rate explanations, on different windows.
const NOV_18 = {
  start: "2026-11-18T00:00:00+00:00",
  end: "2026-12-02T00:00:00+00:00",
  bucket: "hour",
};
const NOV_21 = {
  start: "2026-11-21T00:00:00+00:00",
  end: "2026-12-05T00:00:00+00:00",
  bucket: "hour",
};

const ROWS = [
  row({ id: "a", window: NOV_18 }),
  row({
    id: "b",
    family: "noise",
    headline: "Not a real change",
    label: "cost",
    metric: { type: "system_metric", id: "cost" },
  }),
  row({
    id: "c",
    family: "users",
    window: NOV_21,
    truth_status: "recovered",
    recovered_at: "2026-12-03T05:00:00+00:00",
  }),
  row({
    id: "d",
    status: "running",
    headline: null,
    family: null,
    confidence: null,
    snapshot_at: null,
  }),
];

// Changes as the events read returns them, at times relative to now: three
// this week, one the week before.
const daysAgo = (n) => new Date(NOW - n * DAY_MS).toISOString();
const change = (id, kind, label, days) => ({
  id,
  kind,
  at: daysAgo(days),
  label,
  ramp: null,
  origin: `${kind} on spans`,
  ref: "",
  diff: null,
});
const PROMPT_V24 = change("prompt:bot:v24", "prompt", "Prompt v2.4", 2);
const MODEL = change("model:gpt-4.1", "model", "gpt-4.1", 3);
const KB = change("kb:shipping-faq", "kb", "Shipping FAQ", 4);
const PROMPT_V23 = change("prompt:bot:v23", "prompt", "Prompt v2.3", 10);
const EVENTS = [PROMPT_V24, MODEL, KB, PROMPT_V23];
const SOURCES = [{ source: "prompt", state: "connected", origin: "Prompts" }];

// The series of a number that moved on Nov 24 at 22:00.
const MOVED_SERIES = (values) => ({
  unit: "%",
  points: [
    "2026-11-23T00:00:00+00:00",
    "2026-11-24T00:00:00+00:00",
    "2026-11-25T00:00:00+00:00",
    "2026-11-26T00:00:00+00:00",
  ].map((t, i) => ({ t, value: values[i], n: 100 })),
});
const moved = (before, delta) => ({
  onset: { t: "2026-11-24T22:00:00+00:00", delta, direction: "up" },
  segments: [{ mean: before }, { mean: before + delta }],
  is_noise: false,
});

const snapshot = (summary, result) => ({
  ...summary,
  request: { metric: summary.metric, label: summary.label, window: NOV_18 },
  result,
});

// "a" names Prompt v2.4 as its cause and rules out the model; "c" names
// the model as its cause. Nothing names the knowledge base change.
const DETAILS = {
  a: snapshot(ROWS[0], {
    series: MOVED_SERIES([2, 2, 7, 7]),
    change: moved(2, 5),
    sources: [
      { source: "prompt", state: "cause", event_id: PROMPT_V24.id },
      { source: "model", state: "not_it", event_id: MODEL.id },
    ],
  }),
  b: snapshot(ROWS[1], {
    series: MOVED_SERIES([3, 3.2, 3.1, 3]),
    change: { onset: null, segments: [{ mean: 3 }], is_noise: true },
    sources: [],
  }),
  c: snapshot(ROWS[2], {
    sources: [{ source: "model", state: "cause", event_id: MODEL.id }],
  }),
};

let server;

const listed = (rows) => {
  server.rows = rows;
};

function serve() {
  vi.mocked(axios.get).mockImplementation((url, options = {}) => {
    if (url === PATH) {
      if (server.listError) return Promise.reject(server.listError);
      return Promise.resolve({
        data: { status: true, result: { explanations: server.rows } },
      });
    }
    if (url === EVENTS_PATH) {
      if (server.eventsPending) return new Promise(() => {});
      if (server.eventsError) return Promise.reject(server.eventsError);
      if (server.eventsReply) return Promise.resolve(server.eventsReply);
      const from = Date.parse(options.params.start);
      const to = Date.parse(options.params.end);
      const events = server.events.filter((event) => {
        const at = Date.parse(event.at);
        return at >= from && at < to;
      });
      return Promise.resolve({
        data: { status: true, result: { sources: server.sources, events } },
      });
    }
    const id = DETAIL.exec(url)?.[1];
    if (id && server.details[id]) {
      return Promise.resolve({
        data: { status: true, result: server.details[id] },
      });
    }
    return Promise.reject({ statusCode: id ? server.detailError : 404 });
  });
}

function ExplainerProbe() {
  const { explanationId } = useParams();
  const { state: opened } = useLocation();
  return (
    <>
      <div>explainer page {explanationId}</div>
      <pre data-testid="explainer-state">{JSON.stringify(opened)}</pre>
    </>
  );
}

const newClient = () =>
  new QueryClient({
    // The app's handler: a failed read toasts unless its caller says so.
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: { queries: { retryDelay: 0 } },
  });

function renderPage(url = URL, client = newClient()) {
  const view = render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[url]}>
          <Routes>
            <Route
              path="/dashboard/insights/:observeId/reports/why"
              element={<WhyListPage />}
            />
            <Route
              path="/dashboard/insights/:observeId/reports/why/:explanationId"
              element={<ExplainerProbe />}
            />
            <Route
              path="/dashboard/insights/:observeId/topics"
              element={<div>topics overview</div>}
            />
            <Route path="/404" element={<div>not found page</div>} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
  return { ...view, client };
}

const groupHeadings = () =>
  screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent);
const groupOf = (title) => screen.getByRole("region", { name: title });
const rowsIn = (title) => within(groupOf(title)).getAllByTestId("why-list-row");
const UNEXPLAINED = "Not tied to a number";
const NOISE = "Not a real change";
const HISTORY = "Saved history";
const detailReads = (id) =>
  vi.mocked(axios.get).mock.calls.filter(([url]) => url === `${PATH}${id}/`)
    .length;
// The snapshots of "a", "b" and "c" were asked for, and "a"'s change shows.
const allRead = async () => {
  await waitFor(() =>
    ["a", "b", "c"].forEach((id) => expect(detailReads(id)).toBeGreaterThan(0)),
  );
  await screen.findByTestId("why-card-delta");
  await flush();
};
// Lets the reads already answered settle into the page.
const flush = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
// The header's ⋯ menu, opened.
const openMore = async () => {
  fireEvent.click(await screen.findByRole("button", { name: "More actions" }));
  return screen.findByRole("menu");
};
// Closes the ⋯ menu: an open menu hides the page behind it from roles.
const closeMore = async () => {
  fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
};
// "All changes (N)" from the ⋯ menu, once the changes are read: its popover.
const openAllChanges = async (count) => {
  await openMore();
  fireEvent.click(
    await screen.findByRole("menuitem", { name: `All changes (${count})` }),
  );
  return screen.findByRole("dialog", {
    name: `All changes · Last ${ALL_CHANGES_DAYS} days`,
  });
};
// "Explain a number" from the ⋯ menu: the dialog that starts one.
const explainFromMenu = async () => {
  await openMore();
  fireEvent.click(
    await screen.findByRole("menuitem", { name: "Explain a number" }),
  );
  return screen.findByRole("dialog");
};

beforeEach(() => {
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
  state.licensed = true;
  state.role = "workspace_member";
  state.deployment = { isCloud: false };
  server = {
    rows: ROWS,
    events: [],
    sources: SOURCES,
    details: DETAILS,
    listError: null,
    eventsError: null,
    eventsPending: false,
    detailError: 404,
  };
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.post).mockReset();
  vi.mocked(enqueueSnackbar).mockClear();
  serve();
});

// The generated contract without the Why paths: apiPath refuses them.
function uncontracted() {
  vi.spyOn(apiSurface, "apiPath").mockImplementation((template) => {
    throw new Error(`API path is not in generated contract: ${template}`);
  });
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

describe("The list of change explanations", () => {
  it.each([
    ["a deep link", null],
    [
      "a different project's handoff",
      { from: "observe", sourceProjectId: "p2" },
    ],
  ])(
    "returns to the same project's Topics overview from %s",
    async (_, state) => {
      renderPage({ pathname: URL, state });
      const back = await screen.findByRole("link", { name: "Back to Topics" });
      expect(back).toHaveAttribute(
        "href",
        paths.dashboard.insightsHub.overview("p1"),
      );
      fireEvent.click(back);
      expect(screen.getByText("topics overview")).toBeInTheDocument();
    },
  );

  it("returns to the hub's Insights tab, which it sits under, from the hub", async () => {
    const hub = { inHub: true, projectId: "p1", hasReports: true };
    render(
      <QueryClientProvider client={newClient()}>
        <ThemeProvider theme={theme}>
          <InsightsHubContext.Provider value={hub}>
            <MemoryRouter initialEntries={[URL]}>
              <Routes>
                <Route
                  path="/dashboard/insights/:observeId/reports/why"
                  element={<WhyListPage />}
                />
                <Route
                  path="/dashboard/insights/:observeId/reports"
                  element={<div>reports tab</div>}
                />
              </Routes>
            </MemoryRouter>
          </InsightsHubContext.Provider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    const back = await screen.findByRole("link", { name: "Back to Insights" });
    expect(back).toHaveTextContent(/^Insights$/);
    expect(back).toHaveAttribute(
      "href",
      paths.dashboard.insightsHub.tab("p1", "reports"),
    );
    fireEvent.click(back);
    expect(screen.getByText("reports tab")).toBeInTheDocument();
  });

  it("reads the project's explanations", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    expect(axios.get).toHaveBeenCalledWith(PATH, {
      params: { project_id: "p1" },
      signal: expect.anything(),
    });
  });

  it("groups them: moved your numbers, normal ups and downs, in progress or failed", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    expect(groupHeadings()).toEqual([
      "Moved your numbers",
      NOISE,
      "In progress or failed",
    ]);
    expect(rowsIn("Moved your numbers")).toHaveLength(2);
    expect(rowsIn(NOISE)).toHaveLength(1);
    expect(rowsIn("In progress or failed")).toHaveLength(1);
    // With no change this week that nothing names, no heading promises one.
    await allRead();
    expect(screen.queryByText(UNEXPLAINED)).toBeNull();
  });

  it("names each card by its number, and opens its explanation", async () => {
    renderPage();
    await allRead();
    const [first] = rowsIn("Moved your numbers");
    // Named by the number it explains, with the change beside it, and no
    // question.
    expect(first).toHaveTextContent(/Error rate\s*7% ↑5/);
    expect(first).not.toHaveTextContent("Why did");
    const title = within(first).getByTestId("why-card-title");
    expect(title).toHaveTextContent(/^Error rate$/);
    // The card is a link: its text has no hover-only tooltip of its own.
    expect(title).not.toHaveAttribute("title");
    expect(within(first).getByTestId("why-row-line")).not.toHaveAttribute(
      "title",
    );
    expect(within(first).getByTestId("why-row-family")).toHaveTextContent(
      /^Your agent changed$/,
    );
    expect(within(first).getByTestId("why-row-line")).toHaveTextContent(
      /^Prompt v2\.4 · 30 of 31 points$/,
    );
    // As the design's card: "See why" beside the cause.
    expect(first).toHaveTextContent(/30 of 31 pointsSee why/);
    expect(within(first).getByTestId("why-row-confidence")).toHaveTextContent(
      /^Likely$/,
    );
    expect(first).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/reports/why/a",
    );
    fireEvent.click(first);
    expect(await screen.findByText("explainer page a")).toBeInTheDocument();
  });

  it("tells two explanations of one measure apart by their window", async () => {
    renderPage();
    await allRead();
    const [first, second] = rowsIn("Moved your numbers");
    // Both explain the error rate.
    expect(within(first).getByTestId("why-card-title")).toHaveTextContent(
      /^Error rate$/,
    );
    expect(within(second).getByTestId("why-card-title")).toHaveTextContent(
      /^Error rate$/,
    );
    expect(within(first).getByTestId("why-row-window")).toHaveTextContent(
      /^Nov 18 – Dec 1$/,
    );
    expect(within(second).getByTestId("why-row-window")).toHaveTextContent(
      /^Nov 21 – Dec 4$/,
    );
  });

  it("keeps what moved before the line's two weeks under Saved history, still linked", async () => {
    const old = row({ id: "old", window: NOV_18 });
    listed([old]);
    // Read over days that end this week, but the number moved before the
    // two weeks the count line names (Nov 18 – Dec 1).
    server.details = {
      old: snapshot(old, {
        series: MOVED_SERIES([2, 2, 7, 7]),
        change: {
          ...moved(2, 5),
          onset: { t: "2026-11-16T00:00:00+00:00", delta: 5, direction: "up" },
        },
        sources: [],
      }),
    };
    renderPage();
    const history = await screen.findByRole("region", { name: HISTORY });
    const [kept] = within(history).getAllByTestId("why-list-row");
    expect(kept).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/reports/why/old",
    );
    expect(screen.queryByText("Moved your numbers")).toBeNull();
    await waitFor(() =>
      expect(screen.getByTestId("why-list-count")).toHaveTextContent(
        /^0 changes · .* · 0 moved a number$/,
      ),
    );
  });

  it("lists a number that moved ten days ago under Moved your numbers, and says no change moved it", async () => {
    const earlier = row({ id: "earlier", window: NOV_18 });
    listed([earlier]);
    // Before the last seven days, inside the two weeks the line names.
    server.details = {
      earlier: snapshot(earlier, {
        series: MOVED_SERIES([2, 2, 7, 7]),
        change: {
          ...moved(2, 5),
          onset: { t: "2026-11-21T00:00:00+00:00", delta: 5, direction: "up" },
        },
        sources: [],
      }),
    };
    renderPage();
    const [card] = await screen.findAllByTestId("why-list-row");
    expect(
      within(groupOf("Moved your numbers")).getByTestId("why-list-row"),
    ).toBe(card);
    expect(screen.queryByRole("region", { name: HISTORY })).toBeNull();
    // No change is named as moving it, so the line claims none, and does not
    // say "0" above a number that moved either.
    await waitFor(() =>
      expect(screen.getByTestId("why-list-count")).toHaveTextContent(
        /^\d+ changes? · [^·]*$/,
      ),
    );
  });

  it("keeps the answer line to ten words, with how sure as a chip", async () => {
    const headline = "one two three four five six seven eight nine ten eleven";
    listed([row({ id: "w", headline, confidence: "timing_only" })]);
    renderPage();
    const [only] = await screen.findAllByTestId("why-list-row");
    const line = within(only).getByTestId("why-row-line");
    expect(line.textContent.split(/\s+/).length).toBeLessThanOrEqual(10);
    expect(line).toHaveTextContent(
      /^one two three four five six seven eight nine ten$/,
    );
    expect(within(only).getByTestId("why-row-confidence")).toHaveTextContent(
      "Only timing so far",
    );
  });

  it("shows no chip for very likely", async () => {
    listed([row({ id: "v", confidence: "very_likely" })]);
    renderPage();
    const [only] = await screen.findAllByTestId("why-list-row");
    expect(within(only).queryByTestId("why-row-confidence")).toBeNull();
  });

  it("says when a saved snapshot's numbers are from", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const [saved] = rowsIn("Moved your numbers");
    expect(within(saved).getByTestId("why-row-as-of")).toHaveTextContent(
      "Numbers as of Dec 2, 00:00 UTC",
    );
  });

  it("keeps the date in each row link's name", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const movedGroup = groupOf("Moved your numbers");
    expect(
      within(movedGroup).getAllByRole("link", {
        name: /Numbers as of Dec 2, 00:00 UTC/,
      }),
    ).toHaveLength(2);
  });

  it("marks a change that has recovered since it was saved", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const [still, recovered] = rowsIn("Moved your numbers");
    expect(within(still).queryByTestId("why-row-recovered")).toBeNull();
    expect(
      within(recovered).getByTestId("why-row-recovered"),
    ).toHaveTextContent("Recovered on Dec 3");
  });

  it("says a saved change is still true, and when that was last seen", async () => {
    const [first, ...rest] = ROWS;
    const checked = {
      ...first,
      snapshot_at: "2026-11-30T00:00:00+00:00",
      truth_checked_at: "2026-12-01T09:00:00+00:00",
    };
    listed([checked, ...rest]);
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const [still, recovered] = rowsIn("Moved your numbers");
    expect(within(still).getByTestId("why-row-still-true")).toHaveTextContent(
      "Still true on Dec 1",
    );
    expect(within(recovered).queryByTestId("why-row-still-true")).toBeNull();
    const [noise] = rowsIn(NOISE);
    expect(within(noise).queryByTestId("why-row-still-true")).toBeNull();
  });

  it("says when a card's topic is no longer in the project", async () => {
    const [first, ...rest] = ROWS;
    listed([{ ...first, topic_gone: true }, ...rest]);
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const [gone, still] = rowsIn("Moved your numbers");
    expect(within(gone).getByTestId("why-row-topic-gone")).toHaveTextContent(
      "Topic removed",
    );
    expect(within(still).queryByTestId("why-row-topic-gone")).toBeNull();
  });

  it("says a noise verdict on the card only where no group title says it", async () => {
    // Saved over days that ended before the two weeks the line names.
    const oldNoise = row({
      id: "n",
      family: "noise",
      headline: "Not a real change",
      window: {
        start: "2026-11-02T00:00:00+00:00",
        end: "2026-11-16T00:00:00+00:00",
      },
    });
    listed([...ROWS, oldNoise]);
    renderPage();
    const history = await screen.findByRole("region", { name: HISTORY });
    const [kept] = within(history).getAllByTestId("why-list-row");
    expect(kept).toHaveTextContent("Not a real change");
    expect(kept).toHaveAttribute("data-grey", "true");
    await allRead();
    const [noise] = rowsIn(NOISE);
    // Named by its number, as every card is.
    expect(within(noise).getByTestId("why-card-title")).toHaveTextContent(
      /^Cost per hour$/,
    );
    expect(noise).not.toHaveTextContent("Not a real change");
    expect(noise).not.toHaveTextContent(NOISE);
  });

  it("shows a run still working by its state, with no date", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const [working] = rowsIn("In progress or failed");
    expect(working).toHaveTextContent("Running");
    expect(within(working).queryByTestId("why-row-as-of")).toBeNull();
  });

  it("opens an explanation saying where from and what it is about", async () => {
    renderPage();
    await allRead();
    const [first] = rowsIn("Moved your numbers");
    fireEvent.click(first);
    expect(await screen.findByText("explainer page a")).toBeInTheDocument();
    const opened = screen.getByTestId("explainer-state").textContent;
    expect(JSON.parse(opened)).toEqual({
      from: "weekly-changes",
      subject: { topic: false, name: "Error rate", lens: null },
    });
  });

  // Opened from Topics (its changes pill), the list hands Topics on, so the
  // explanation keeps Topics highlighted and its first crumb is Topics.
  it("passes a Topics origin on to the explanation it opens", async () => {
    renderPage({ pathname: URL, state: { from: "topics" } });
    await allRead();
    const [first] = rowsIn("Moved your numbers");
    fireEvent.click(first);
    expect(await screen.findByText("explainer page a")).toBeInTheDocument();
    const opened = screen.getByTestId("explainer-state").textContent;
    expect(JSON.parse(opened)).toEqual({
      from: "topics",
      subject: { topic: false, name: "Error rate", lens: null },
    });
  });

  it("names a topic's explanation by its topic for the page it opens", async () => {
    const metric = {
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: "t1",
      lens: "want",
      name: "Refund status",
    };
    listed([row({ id: "t", status: "running", metric, label: "" })]);
    renderPage();
    const [working] = await screen.findAllByTestId("why-list-row");
    fireEvent.click(working);
    expect(await screen.findByText("explainer page t")).toBeInTheDocument();
    const opened = screen.getByTestId("explainer-state").textContent;
    expect(JSON.parse(opened).subject).toEqual({
      topic: true,
      name: "Refund status",
      lens: "want",
    });
  });

  it("marks a saved explanation beside its title", async () => {
    listed([
      row({ id: "a", window: NOV_18, saved_at: "2026-12-01T09:00:00+00:00" }),
      ROWS[2],
      row({ id: "d", status: "running", saved_at: "2026-12-01T09:00:00Z" }),
    ]);
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const [saved, other] = rowsIn("Moved your numbers");
    const mark = within(saved).getByTestId("why-row-saved");
    expect(mark).toHaveAttribute("aria-label", "Saved");
    expect(within(other).queryByTestId("why-row-saved")).toBeNull();
    fireEvent.mouseOver(mark);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(/^Saved$/);
    const [working] = rowsIn("In progress or failed");
    expect(within(working).getByTestId("why-row-saved")).toBeInTheDocument();
  });

  it("shows rows with every field missing without making anything up", async () => {
    listed([{ id: "x" }, { id: null }, null]);
    renderPage();
    const rows = await screen.findAllByTestId("why-list-row");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent(/^Why did this number change\?$/);
  });

  it("has only ⋯ in the header, with Explain a number and Mark a change under it", async () => {
    server.events = [PROMPT_V24];
    renderPage();
    await screen.findAllByTestId("why-list-row");
    // As in the design: no button beside the ⋯.
    expect(screen.queryByRole("button", { name: "Add marker" })).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Explain a number" }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: /^All changes/ })).toBeNull();
    // It starts a new explanation, so it is not called saving one.
    expect(
      screen.queryByRole("button", { name: "Save explanation" }),
    ).toBeNull();
    const menu = await openMore();
    expect(
      await within(menu).findByRole("menuitem", { name: "All changes (1)" }),
    ).toBeInTheDocument();
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["All changes (1)", "Explain a number", "Mark a change"]);
  });

  it("opens Mark a change from ⋯", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    // The drawer is mounted only once asked for.
    expect(screen.queryByTestId("why-marker-drawer")).toBeNull();
    const menu = await openMore();
    fireEvent.click(
      within(menu).getByRole("menuitem", { name: "Mark a change" }),
    );
    const drawer = await screen.findByRole("dialog", { name: "Mark a change" });
    fireEvent.click(within(drawer).getByRole("button", { name: "Close" }));
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Mark a change" }),
      ).toBeNull(),
    );
  });
});

describe("A cause the explainer folded a release into", () => {
  // As the demo seeds it: Prompt v2.4 is the cause, and its release marker,
  // a minute before it, is folded into it. The week's read finds no prompt
  // version, so it lists the release on its own, in the Agent lane.
  const RELEASE = {
    ...change(
      "agent:Prompt v2.4:4be1c0d2:20261129T1000",
      "agent",
      "Prompt v2.4",
      2,
    ),
    origin: "from release markers",
  };
  const FOLDED = {
    ...PROMPT_V24,
    release: {
      kind: "agent",
      id: RELEASE.id,
      label: RELEASE.label,
      at: RELEASE.at,
    },
  };

  beforeEach(() => {
    listed([ROWS[0]]);
    server.events = [RELEASE];
    server.details = {
      a: snapshot(ROWS[0], {
        ...DETAILS.a.result,
        events: [FOLDED],
        cause_event_id: PROMPT_V24.id,
        verdict: { kind: "cause", headline: "Prompt v2.4 · 30 of 31 points" },
      }),
    };
  });

  it("titles the card by its number and ends it with its cause", async () => {
    renderPage();
    const delta = await screen.findByTestId("why-card-delta");
    const [card] = rowsIn("Moved your numbers");
    expect(card).toContainElement(delta);
    expect(card).toHaveTextContent(/Error rate\s*7% ↑5/);
    await waitFor(() =>
      expect(within(card).getByTestId("why-row-line")).toHaveTextContent(
        /^Cause Prompt v2\.4$/,
      ),
    );
    expect(within(card).getByTestId("why-row-cause-role")).toHaveTextContent(
      /^Cause$/,
    );
  });

  // The page once every snapshot is read and the popover is closed: the
  // popover hides the page behind it from roles.
  const closedPage = async (dialog) => {
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await flush();
    // The cards are there to be found, so a missing group is missing.
    expect(rowsIn("Moved your numbers")).toHaveLength(1);
  };

  it("tags the release as the cause in All changes, and not as not explained", async () => {
    renderPage();
    await screen.findByTestId("why-card-delta");
    const dialog = await openAllChanges(1);
    // In the lane of the prompt version it is, as its explanation shows it.
    const role = () => within(dialog).getByTestId("why-all-changes-role");
    await waitFor(() => expect(role()).toHaveTextContent(/^Prompts · Cause$/));
    expect(within(dialog).getByTestId("why-all-changes-row")).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/reports/why/a",
    );
    await closedPage(dialog);
    expect(screen.queryByRole("region", { name: UNEXPLAINED })).toBeNull();
    expect(screen.queryByText(UNEXPLAINED)).toBeNull();
  });

  it("reads a release an older snapshot saved beside the prompt version as that version", async () => {
    // Saved before the explainer folded releases: the release is its own
    // event in the Agent lane, a minute before the version it names.
    server.details = {
      a: snapshot(ROWS[0], {
        ...DETAILS.a.result,
        events: [PROMPT_V24, RELEASE],
        cause_event_id: PROMPT_V24.id,
        verdict: { kind: "cause", headline: "Prompt v2.4 · 30 of 31 points" },
      }),
    };
    renderPage();
    await screen.findByTestId("why-card-delta");
    const dialog = await openAllChanges(1);
    const role = () => within(dialog).getByTestId("why-all-changes-role");
    await waitFor(() => expect(role()).toHaveTextContent(/^Prompts · Cause$/));
    await closedPage(dialog);
    expect(screen.queryByText(UNEXPLAINED)).toBeNull();
  });

  it("still files a release no snapshot names under Not tied to a number", async () => {
    // The same release, and a snapshot that names no prompt version: the
    // group the tests above find missing shows here.
    server.details = {
      a: snapshot(ROWS[0], {
        ...DETAILS.a.result,
        sources: [],
        events: [RELEASE],
      }),
    };
    renderPage();
    expect(
      await screen.findByRole("region", { name: UNEXPLAINED }),
    ).toBeInTheDocument();
  });
});

describe("What changed", () => {
  beforeEach(() => {
    server.events = EVENTS;
  });

  it("says the speech changes were not checked when their read was too big", async () => {
    const base = vi.mocked(axios.get).getMockImplementation();
    vi.mocked(axios.get).mockImplementation(async (url, options) => {
      const reply = await base(url, options);
      if (url !== EVENTS_PATH) return reply;
      const result = { ...reply.data.result, unchecked: ["speech"] };
      return { data: { ...reply.data, result } };
    });
    renderPage();
    expect(await screen.findByTestId("why-list-partial")).toHaveTextContent(
      /^Speech changes not checked: too much data$/,
    );
    // The changes it could read are still listed and counted.
    await waitFor(() =>
      expect(screen.getByTestId("why-list-count")).toHaveTextContent(
        /^4 changes · /,
      ),
    );
  });

  it("adds no note when every part of every lane was checked", async () => {
    renderPage();
    await waitFor(() =>
      expect(screen.getByTestId("why-list-count")).toHaveTextContent(
        /^4 changes · /,
      ),
    );
    expect(screen.queryByTestId("why-list-partial")).toBeNull();
  });

  it("says what each card is in its title's tooltip", async () => {
    renderPage();
    const title = await screen.findByRole("heading", {
      level: 2,
      name: "What changed",
    });
    fireEvent.mouseOver(title);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Each card explains one number that moved and what led to it.",
    );
  });

  it("is the page's title, with the two weeks' changes, their days and how many moved", async () => {
    renderPage();
    expect(
      await screen.findByRole("heading", {
        level: 2,
        name: "What changed",
      }),
    ).toBeInTheDocument();
    // The same fourteen days All changes lists: Prompt v2.4 and the model
    // are causes, the knowledge base and Prompt v2.3 are named by none.
    const span = windowText(allChangesWindow());
    await waitFor(() =>
      expect(screen.getByTestId("why-list-count")).toHaveTextContent(
        new RegExp(`^4 changes · ${span} · 2 moved a number$`),
      ),
    );
    // The count opens every change, as All changes does.
    fireEvent.click(screen.getByRole("button", { name: "4 changes" }));
    const popover = await screen.findByRole("dialog", {
      name: `All changes · Last ${ALL_CHANGES_DAYS} days`,
    });
    expect(within(popover).getAllByTestId("why-all-changes-row")).toHaveLength(
      4,
    );
    // A change no explanation names says what it is in a toast.
    const kb = within(popover)
      .getAllByTestId("why-all-changes-row")
      .find((item) => item.textContent.startsWith("Shipping FAQ"));
    fireEvent.click(kb);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      `Shipping FAQ · ${formatWhen(KB.at)} · Knowledge base · kb on spans`,
      { variant: "info" },
    );
    fireEvent.keyDown(popover, { key: "Escape" });
    // One read of the changes, over fourteen whole UTC days.
    const reads = vi
      .mocked(axios.get)
      .mock.calls.filter(([url]) => url === EVENTS_PATH)
      .map(([, options]) => options.params);
    expect(reads).toHaveLength(1);
    expect(reads[0]).toMatchObject({
      start: "2026-11-18T00:00:00.000Z",
      end: "2026-12-02T00:00:00.000Z",
    });
  });

  it("reads the two weeks to an end the server takes just after UTC midnight", async () => {
    // Ten minutes into Dec 1 the window's end is almost a day ahead: the
    // read ends a day less an hour ahead, for a browser clock ahead of the
    // server's. The days the window names stay the same.
    vi.setSystemTime(Date.parse("2026-12-01T00:10:00Z"));
    renderPage();
    const reads = () =>
      vi.mocked(axios.get).mock.calls.filter(([url]) => url === EVENTS_PATH);
    await waitFor(() => expect(reads()).toHaveLength(1));
    expect(reads()[0][1].params).toMatchObject({
      start: "2026-11-18T00:00:00.000Z",
      end: "2026-12-01T23:10:00.000Z",
    });
    expect(allChangesWindow().end).toBe("2026-12-02T00:00:00.000Z");
  });

  it("shows the days alone when their changes cannot be read", async () => {
    server.sources = [
      { source: "prompt", state: "unavailable", origin: "Prompts" },
    ];
    const { client } = renderPage();
    await screen.findAllByTestId("why-list-row");
    // The changes read has answered, not just started.
    const key = recentChangeKeys.list("p1", allChangesWindow().end);
    await waitFor(() =>
      expect(client.getQueryState(key)?.status).toBe("success"),
    );
    await flush();
    expect(screen.getByTestId("why-list-count")).toHaveTextContent(
      new RegExp(`^Last 14 days · ${windowText(allChangesWindow())}$`),
    );
  });

  it("draws a card with the change and the changed stretch in red when worse", async () => {
    renderPage();
    await allRead();
    const [card] = rowsIn("Moved your numbers");
    expect(within(card).getByTestId("why-card-delta")).toHaveTextContent(
      /^7% ↑5$/,
    );
    expect(within(card).getByTestId("why-card-spark")).toBeInTheDocument();
    // Four daily points, each drawn across its whole day: the box runs 96
    // hours. The change was found late on Nov 24, and the snapshot does not
    // say where its after side starts, so it shows from the nearest
    // midnight, Nov 25, 48 hours in, where the line steps to the new level.
    const marker = within(card).getByTestId("why-card-onset");
    expect(Number(marker.getAttribute("x1"))).toBeCloseTo((48 / 96) * 300);
    expect(marker.getAttribute("x2")).toBe(marker.getAttribute("x1"));
    expect(within(card).getByTestId("why-card-spark-change")).toHaveAttribute(
      "stroke",
      theme.palette.status.danger.solid,
    );
  });

  it("draws the changed stretch in green when the change is good", async () => {
    listed([ROWS[0]]);
    server.details = {
      a: snapshot(ROWS[0], {
        series: MOVED_SERIES([7, 7, 2, 2]),
        change: moved(7, -5),
        sources: [],
      }),
    };
    renderPage();
    const delta = await screen.findByTestId("why-card-delta");
    expect(delta).toHaveTextContent(/^2% ↓5$/);
    expect(screen.getByTestId("why-card-spark-change")).toHaveAttribute(
      "stroke",
      theme.palette.status.success.solid,
    );
  });

  it.each([
    // Early on Nov 25, the first day mostly at the new level: Nov 25, 48 of
    // the box's 96 hours in, where the line steps.
    ["2026-11-25T06:00:00+00:00", 48],
    // Found at Nov 25's own start: 48 hours in.
    ["2026-11-25T00:00:00+00:00", 48],
    // Late on Nov 24: from Nov 25 too.
    ["2026-11-24T20:00:00+00:00", 48],
  ])(
    "marks a change at %s on the step into the new level",
    async (t, hours) => {
      listed([ROWS[0]]);
      server.details = {
        a: snapshot(ROWS[0], {
          series: MOVED_SERIES([2, 2, 7, 7]),
          change: { ...moved(2, 5), onset: { t, delta: 5, direction: "up" } },
          sources: [],
        }),
      };
      renderPage();
      const marker = await screen.findByTestId("why-card-onset");
      const x = Number(marker.getAttribute("x1"));
      expect(x).toBeCloseTo((hours / 96) * 300);
      // The coloured stretch starts on the mark, where the day before ends at
      // the old level, then steps up there: the step is in the change's
      // colour.
      const path = screen
        .getByTestId("why-card-spark-change")
        .getAttribute("d");
      const [first, second] = [...path.matchAll(/[ML]([\d.]+),([\d.]+)/g)];
      expect(Number(first[1])).toBeCloseTo(x, 0);
      expect(Number(second[1])).toBeCloseTo(x, 0);
      // Higher is further up the box: the new level is above the old.
      expect(Number(second[2])).toBeLessThan(Number(first[2]));
    },
  );

  it("shows the change from where the run's after days start, as Compare names them", async () => {
    // A comparison around a release early on Nov 25: the run leaves that
    // day out, and its after side starts on Nov 26.
    listed([ROWS[0]]);
    server.details = {
      a: snapshot(ROWS[0], {
        series: {
          unit: "%",
          points: [
            { t: "2026-11-23T00:00:00+00:00", value: 2, n: 100 },
            { t: "2026-11-24T00:00:00+00:00", value: 2, n: 100 },
            { t: "2026-11-26T00:00:00+00:00", value: 7, n: 100 },
          ],
        },
        change: {
          ...moved(2, 5),
          onset: { t: "2026-11-25T06:00:00+00:00", delta: 5, direction: "up" },
          segments: [
            {
              start: "2026-11-23T00:00:00+00:00",
              end: "2026-11-24T00:00:00+00:00",
              mean: 2,
            },
            {
              start: "2026-11-26T00:00:00+00:00",
              end: "2026-11-26T00:00:00+00:00",
              mean: 7,
            },
          ],
        },
        sources: [],
      }),
    };
    renderPage();
    const marker = await screen.findByTestId("why-card-onset");
    // Three days and the day left out: 96 hours, Nov 26 72 hours in.
    const x = Number(marker.getAttribute("x1"));
    expect(x).toBeCloseTo((72 / 96) * 300);
    // The line breaks over the day left out rather than falling across it,
    // so the coloured stretch starts on the mark.
    const d = screen.getByTestId("why-card-spark-change").getAttribute("d");
    expect(d).toMatch(/^M[\d.]+,[\d.]+ L[\d.]+/);
    expect(Number(d.match(/^M([\d.]+),/)[1])).toBeCloseTo(x, 0);
  });

  it("marks nothing for a change after the last point", async () => {
    listed([ROWS[0]]);
    server.details = {
      a: snapshot(ROWS[0], {
        series: MOVED_SERIES([2, 2, 2, 7]),
        change: {
          ...moved(2, 5),
          onset: { t: "2026-11-26T18:00:00+00:00", delta: 5, direction: "up" },
        },
        sources: [],
      }),
    };
    renderPage();
    expect(await screen.findByTestId("why-card-spark")).toBeInTheDocument();
    expect(screen.queryByTestId("why-card-onset")).toBeNull();
    expect(screen.queryByTestId("why-card-spark-change")).toBeNull();
  });

  it("draws no change and no line for a snapshot without a series", async () => {
    renderPage();
    // The group fills only once every snapshot is read.
    await screen.findByRole("region", { name: UNEXPLAINED });
    const [, withoutSeries] = rowsIn("Moved your numbers");
    expect(within(withoutSeries).queryByTestId("why-card-spark")).toBeNull();
    expect(within(withoutSeries).queryByTestId("why-card-delta")).toBeNull();
    expect(
      within(withoutSeries).getByTestId("why-card-title"),
    ).toHaveTextContent(/^Error rate$/);
  });

  it("draws a card from its summary while its snapshot is not read", async () => {
    server.details = {};
    renderPage();
    await screen.findAllByTestId("why-list-row");
    await waitFor(() =>
      expect(
        vi.mocked(axios.get).mock.calls.some(([url]) => DETAIL.test(url)),
      ).toBe(true),
    );
    const [card] = rowsIn("Moved your numbers");
    expect(within(card).getByTestId("why-card-title")).toHaveTextContent(
      /^Error rate$/,
    );
    // Its answer line is the summary's headline until a cause is read.
    expect(within(card).getByTestId("why-row-line")).toHaveTextContent(
      /^Prompt v2\.4 · 30 of 31 points$/,
    );
    expect(within(card).queryByTestId("why-card-spark")).toBeNull();
  });

  it("puts noise in grey cards under Not a real change, with no coloured stretch", async () => {
    renderPage();
    await allRead();
    const [noise] = rowsIn(NOISE);
    expect(noise).toHaveAttribute("data-grey", "true");
    expect(within(noise).getByTestId("why-card-spark")).toBeInTheDocument();
    expect(within(noise).queryByTestId("why-card-spark-change")).toBeNull();
    // The grey eyebrow says what kind it is, as the design's card does.
    expect(within(noise).getByTestId("why-row-family")).toHaveTextContent(
      "Normal ups and downs",
    );
  });

  it("lists the changes no explanation names under Not tied to a number", async () => {
    renderPage();
    const group = await screen.findByRole("region", { name: UNEXPLAINED });
    const cards = within(group).getAllByTestId("why-unexplained-card");
    // The prompt and the model are named; the other two of the four the line
    // counts are here, over the same fourteen days.
    expect(cards).toHaveLength(2);
    expect(cards[0]).toHaveTextContent("Prompt v2.3");
    expect(cards[1]).toHaveTextContent("Shipping FAQ");
    expect(cards[1]).toHaveTextContent(formatWhen(KB.at).split(",")[0]);
    expect(within(group).queryAllByRole("link")).toHaveLength(0);
    expect(groupHeadings()).toEqual([
      "Moved your numbers",
      UNEXPLAINED,
      NOISE,
      "In progress or failed",
    ]);
  });

  // The one change of the two weeks is a model switch, and the one run that
  // read it found it came after its number moved: no card names it, so the
  // page has to, or its count is of nothing.
  it("names a change that an explanation found came after", async () => {
    const at = daysAgo(8);
    const id = "model:openai/gpt-5.1:1";
    const switched = { ...MODEL, at, id, label: "gpt-4o → gpt-5.1" };
    server.events = [switched];
    listed([ROWS[0]]);
    server.details = {
      a: snapshot(ROWS[0], {
        ...DETAILS.a.result,
        cause_event_id: null,
        waterfall: [],
        events: [switched],
        sources: [{ source: "model", state: "after", event_id: id }],
      }),
    };
    renderPage();
    const group = await screen.findByRole("region", { name: UNEXPLAINED });
    const card = within(group).getByTestId("why-unexplained-card");
    expect(card).toHaveTextContent("gpt-4o → gpt-5.1");
    expect(card).toHaveTextContent(formatWhen(at).split(",")[0]);
    fireEvent.mouseOver(card);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(/Came after$/);
    expect(screen.getByTestId("why-list-count")).toHaveTextContent(
      /^1 change · /,
    );
  });

  it("marks only a card whose cause a replay confirmed as Replayed", async () => {
    server.details = {
      ...DETAILS,
      a: snapshot(ROWS[0], { ...DETAILS.a.result, replay_confirmed: true }),
    };
    renderPage();
    expect(await screen.findByTestId("why-row-replayed")).toHaveTextContent(
      "Replayed",
    );
    expect(screen.getAllByTestId("why-row-replayed")).toHaveLength(1);
  });

  it("files a change every explanation ruled out under No effect found", async () => {
    // "a" checked the knowledge base change too, and ruled it out.
    server.details = {
      ...DETAILS,
      a: snapshot(ROWS[0], {
        ...DETAILS.a.result,
        sources: [
          ...DETAILS.a.result.sources,
          { source: "kb", state: "not_it", event_id: KB.id },
        ],
      }),
    };
    renderPage();
    const group = await screen.findByRole("region", {
      name: "No effect found",
    });
    const cards = within(group).getAllByTestId("why-no-effect-card");
    expect(cards).toHaveLength(1);
    expect(cards[0]).toHaveTextContent("Shipping FAQ");
    fireEvent.mouseOver(cards[0]);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Knowledge base · kb on spans · No measurable effect on the numbers explained",
    );
    // It is no longer a change no explanation names.
    const loose = screen.getByRole("region", { name: UNEXPLAINED });
    expect(loose).not.toHaveTextContent("Shipping FAQ");
    expect(groupHeadings()).toEqual([
      "Moved your numbers",
      "No effect found",
      UNEXPLAINED,
      NOISE,
      "In progress or failed",
    ]);
  });

  it("takes a change out of No effect found once a newer run of the number leaves it open", async () => {
    // Error rate was asked about twice, "a" after "older": the first run
    // ruled the knowledge base change out, the second could not tell.
    const older = row({ id: "older", window: NOV_18 });
    listed([ROWS[0], older]);
    const asked = (summary, state) =>
      snapshot(summary, {
        ...DETAILS.a.result,
        sources: [
          { source: "prompt", state: "cause", event_id: PROMPT_V24.id },
          { source: "kb", state, event_id: KB.id },
        ],
      });
    server.details = {
      a: asked(ROWS[0], "not_tested"),
      older: asked(older, "not_it"),
    };
    renderPage();
    const loose = await screen.findByRole("region", { name: UNEXPLAINED });
    expect(loose).toHaveTextContent("Shipping FAQ");
    expect(
      screen.queryByRole("region", { name: "No effect found" }),
    ).toBeNull();
  });

  it("counts and labels only what the shown answer of a move names", async () => {
    // Error rate was asked about twice, "a" after "older": the first run
    // named the prompt version, the second the model.
    const older = row({ id: "older", window: NOV_18 });
    listed([ROWS[0], older]);
    const asked = (summary, prompt, model) =>
      snapshot(summary, {
        ...DETAILS.a.result,
        sources: [
          { source: "prompt", state: prompt, event_id: PROMPT_V24.id },
          { source: "model", state: model, event_id: MODEL.id },
        ],
      });
    server.details = {
      a: asked(ROWS[0], "not_it", "cause"),
      older: asked(older, "cause", "not_it"),
    };
    renderPage();
    const ruledOut = await screen.findByRole("region", {
      name: "No effect found",
    });
    expect(ruledOut).toHaveTextContent("Prompt v2.4");
    expect(rowsIn("Moved your numbers")).toHaveLength(1);
    expect(screen.getByText(/· 1 moved a number$/)).toBeInTheDocument();
  });

  it("files a change after every saved window as not explained, not as no effect", async () => {
    // Every snapshot read days that ended before this change.
    const ended = {
      start: "2026-11-13T00:00:00+00:00",
      end: "2026-11-27T00:00:00+00:00",
      bucket: "hour",
    };
    server.details = Object.fromEntries(
      Object.entries(DETAILS).map(([id, detail]) => [
        id,
        { ...detail, request: { ...detail.request, window: ended } },
      ]),
    );
    server.events = [change("kb:returns", "kb", "Returns FAQ", 0.5)];
    renderPage();
    const group = await screen.findByRole("region", { name: UNEXPLAINED });
    expect(within(group).getByTestId("why-unexplained-card")).toHaveTextContent(
      "Returns FAQ",
    );
    expect(screen.queryByText("Changed, no effect")).toBeNull();
  });

  it("names a change's lane and where it was read in its tooltip", async () => {
    renderPage();
    const group = await screen.findByRole("region", { name: UNEXPLAINED });
    const cards = within(group).getAllByTestId("why-unexplained-card");
    fireEvent.mouseOver(cards[1]);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Knowledge base · kb on spans$/,
    );
  });

  it("files no change under Not tied to a number while a snapshot cannot be read", async () => {
    server.detailError = 500;
    server.details = { a: DETAILS.a, b: DETAILS.b };
    renderPage();
    // The changes are read: All changes is offered.
    await openMore();
    await screen.findByTestId("why-all-changes");
    await closeMore();
    // The first read and two retries.
    await waitFor(() => expect(detailReads("c")).toBe(3));
    await flush();
    expect(screen.queryByText(UNEXPLAINED)).toBeNull();
    expect(rowsIn("Moved your numbers")).toHaveLength(2);
  });

  it("lists every change as tied to no number when no explanation is saved", async () => {
    listed([]);
    renderPage();
    // As the design's list: the changes under the count line, none
    // of them explained yet, rather than only "nothing saved".
    expect(await screen.findByText(UNEXPLAINED)).toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { name: "No explanations saved yet" }),
    ).toBeNull();
    expect(
      screen.queryByText("No changes found in the last 14 days"),
    ).toBeNull();
    const menu = await openMore();
    expect(
      await within(menu).findByRole("menuitem", { name: "All changes (4)" }),
    ).toBeInTheDocument();
  });

  it("files no change under Not tied to a number while only runs are working", async () => {
    listed([ROWS[3]]);
    renderPage();
    await openMore();
    await screen.findByRole("menuitem", { name: "All changes (4)" });
    await closeMore();
    await flush();
    expect(rowsIn("In progress or failed")).toHaveLength(1);
    expect(screen.queryByText(UNEXPLAINED)).toBeNull();
  });

  it("lists an answer of too few to tell under Not enough data, not as a run that broke", async () => {
    const few = row({
      id: "few",
      family: null,
      confidence: null,
      headline: "Too few to tell",
      window: NOV_18,
    });
    listed([few, ROWS[3]]);
    server.details = {
      few: snapshot(few, {
        series: MOVED_SERIES([90, 90, 100, 100]),
        change: { onset: null, segments: [{ mean: 90 }], is_noise: true },
        sources: [],
      }),
    };
    renderPage();
    await screen.findByRole("region", { name: "Not enough data" });
    const [answer] = rowsIn("Not enough data");
    expect(within(answer).getByTestId("why-row-line")).toHaveTextContent(
      "Too few to tell",
    );
    expect(rowsIn("In progress or failed")).toHaveLength(1);
  });

  it("reads again a snapshot kept from before its run finished", async () => {
    listed([ROWS[0]]);
    const client = newClient();
    client.setQueryData(whyKeys.explanation("a"), {
      ...DETAILS.a,
      status: "running",
      result: {},
    });
    renderPage(URL, client);
    expect(await screen.findByTestId("why-card-delta")).toHaveTextContent(
      /^7% ↑5$/,
    );
    expect(detailReads("a")).toBe(1);
  });

  it("leaves the changes and the count out on a 503, with no toast", async () => {
    server.eventsError = { statusCode: 503, result: "Change events are busy" };
    renderPage();
    await allRead();
    // The changes read has answered.
    await waitFor(() =>
      expect(
        vi.mocked(axios.get).mock.calls.filter(([url]) => url === EVENTS_PATH),
      ).toHaveLength(1),
    );
    await flush();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(screen.getByTestId("why-list-count")).toHaveTextContent(
      new RegExp(`^Last 14 days · ${windowText(allChangesWindow())}$`),
    );
    expect(rowsIn("Moved your numbers")).toHaveLength(2);
    expect(screen.queryByText(UNEXPLAINED)).toBeNull();
    // ⋯ offers only Explain a number.
    const menu = await openMore();
    expect(within(menu).getByTestId("why-explain")).toBeInTheDocument();
    expect(screen.queryByTestId("why-all-changes")).toBeNull();
  });

  it("leaves the changes out when a source could not be read", async () => {
    server.sources = [
      { source: "prompt", state: "unavailable", origin: "Prompts" },
    ];
    renderPage();
    await allRead();
    expect(screen.queryByText(UNEXPLAINED)).toBeNull();
    const menu = await openMore();
    expect(within(menu).getByTestId("why-explain")).toBeInTheDocument();
    expect(screen.queryByTestId("why-all-changes")).toBeNull();
  });
});

describe("All changes", () => {
  beforeEach(() => {
    server.events = EVENTS;
  });

  const openAll = async () => {
    await screen.findByRole("region", { name: UNEXPLAINED });
    return openAllChanges(4);
  };

  it("names its span, shows the days it covers, and closes from its ×", async () => {
    renderPage();
    const dialog = await openAll();
    const days = within(dialog).getByTestId("why-all-changes-days");
    expect(days).toHaveTextContent(windowText(allChangesWindow()));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("lists every change of the last two weeks, oldest first", async () => {
    renderPage();
    const dialog = await openAll();
    const rows = within(dialog).getAllByTestId("why-all-changes-row");
    expect(rows).toHaveLength(4);
    expect(rows[0]).toHaveTextContent("Prompt v2.3");
    expect(rows[1]).toHaveTextContent("Shipping FAQ");
    expect(rows[2]).toHaveTextContent("gpt-4.1");
    expect(rows[3]).toHaveTextContent("Prompt v2.4");
    expect(rows[0]).toHaveTextContent(formatWhen(PROMPT_V23.at).split(",")[0]);
  });

  it("gives each its lane and the role the explanation that names it gave it", async () => {
    renderPage();
    const dialog = await openAll();
    const roles = within(dialog)
      .getAllByTestId("why-all-changes-role")
      .map((r) => r.textContent);
    // Where two explanations name the model, the stronger role wins.
    expect(roles).toEqual([
      "Prompts · Not explained",
      "Knowledge base · Not explained",
      "Model & provider · Cause",
      "Prompts · Cause",
    ]);
  });

  it("keeps each whole name on its own line, its lane and role under it", async () => {
    renderPage();
    const dialog = await openAll();
    // The design's two-line row: a long name wraps instead of being cut to a
    // few letters beside the lane and role ("refund.cr…").
    const names = within(dialog).getAllByTestId("why-all-changes-name");
    expect(names).toHaveLength(4);
    ["Prompt v2.3", "Shipping FAQ", "gpt-4.1", "Prompt v2.4"].forEach(
      (label, i) => expect(names[i]).toHaveTextContent(label),
    );
    names.forEach((name) =>
      expect(name).not.toHaveClass("MuiTypography-noWrap"),
    );
    within(dialog)
      .getAllByTestId("why-all-changes-role")
      .forEach((role) => expect(role).not.toHaveClass("MuiTypography-noWrap"));
  });

  it("links each change an explanation measured, two in one lane too", async () => {
    const hotfix = change("prompt:bot:v24-1", "prompt", "Prompt v2.4.1", 1);
    server.events = [...EVENTS, hotfix];
    // "a" measured both prompt changes; its strip keeps one a lane.
    server.details = {
      ...DETAILS,
      a: snapshot(ROWS[0], {
        ...DETAILS.a.result,
        waterfall: [
          { kind: "anchor", label: "Before", value: 2 },
          { kind: "step", label: "v2.4", d: 3, event_id: PROMPT_V24.id },
          { kind: "step", label: "v2.4.1", d: 2, event_id: hotfix.id },
          { kind: "anchor", label: "After", value: 7 },
        ],
      }),
    };
    renderPage();
    await screen.findByRole("region", { name: UNEXPLAINED });
    const dialog = await openAllChanges(5);
    expect(
      within(dialog)
        .getAllByTestId("why-all-changes-role")
        .map((r) => r.textContent),
    ).toEqual([
      "Prompts · Not explained",
      "Knowledge base · Not explained",
      "Model & provider · Cause",
      "Prompts · Cause",
      "Prompts · Part cause",
    ]);
    const rows = within(dialog).getAllByTestId("why-all-changes-row");
    [rows[3], rows[4]].forEach((both) =>
      expect(both).toHaveAttribute(
        "href",
        "/dashboard/insights/p1/reports/why/a",
      ),
    );
  });

  it("opens the explanation that names a change", async () => {
    renderPage();
    const dialog = await openAll();
    const rows = within(dialog).getAllByTestId("why-all-changes-row");
    expect(rows[0]).not.toHaveAttribute("href");
    expect(rows[2]).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/reports/why/c",
    );
    fireEvent.click(rows[3]);
    expect(await screen.findByText("explainer page a")).toBeInTheDocument();
  });

  it.each([
    [500, 3],
    [403, 1],
    [404, 1],
  ])("says no change is unexplained after a %s", async (code, reads) => {
    server.detailError = code;
    server.details = { a: DETAILS.a, b: DETAILS.b };
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const dialog = await openAllChanges(4);
    const roles = () =>
      within(dialog)
        .getAllByTestId("why-all-changes-role")
        .map((r) => r.textContent);
    await waitFor(() => expect(roles()).toContain("Prompts · Cause"));
    // A refused read is not tried again; a failed one is, twice.
    await waitFor(() => expect(detailReads("c")).toBe(reads));
    await flush();
    // The model is named by the snapshot that was read, ruled out, which
    // this page's group calls "No effect found"; the knowledge base change
    // has its lane and no role.
    expect(roles()).toEqual([
      "Prompts",
      "Knowledge base",
      "Model & provider · No effect found",
      "Prompts · Cause",
    ]);
  });

  it("drops a kept snapshot's numbers and roles once a new read is refused", async () => {
    listed([ROWS[0]]);
    const client = newClient();
    client.setQueryData(whyKeys.explanation("a"), DETAILS.a);
    renderPage(URL, client);
    expect(await screen.findByTestId("why-card-delta")).toHaveTextContent(
      /^7% ↑5$/,
    );
    const dialog = await openAllChanges(4);
    const rows = () => within(dialog).getAllByTestId("why-all-changes-row");
    await waitFor(() =>
      expect(rows()[3]).toHaveAttribute(
        "href",
        "/dashboard/insights/p1/reports/why/a",
      ),
    );
    // The person lost access to the explanation since it was kept.
    server.details = {};
    server.detailError = 403;
    await act(async () => {
      await client.refetchQueries({ queryKey: whyKeys.explanation("a") });
    });
    await waitFor(() =>
      expect(screen.queryByTestId("why-card-delta")).toBeNull(),
    );
    expect(screen.queryByTestId("why-card-spark")).toBeNull();
    rows().forEach((one) => expect(one).not.toHaveAttribute("href"));
    expect(
      within(dialog)
        .getAllByTestId("why-all-changes-role")
        .map((r) => r.textContent),
    ).toEqual(["Prompts", "Knowledge base", "Model & provider", "Prompts"]);
  });

  it("is offered with a change of ten days ago, which the page lists", async () => {
    listed([]);
    server.events = [PROMPT_V23];
    renderPage();
    const group = await screen.findByRole("region", { name: UNEXPLAINED });
    expect(group).toHaveTextContent("Prompt v2.3");
    expect(screen.queryByText(/^No changes found/)).toBeNull();
    const menu = await openMore();
    expect(
      within(menu).getByRole("menuitem", { name: "All changes (1)" }),
    ).toBeInTheDocument();
  });
});

describe("A full list", () => {
  const many = (n) => Array.from({ length: n }, (_, i) => row({ id: `r${i}` }));

  it("limits concurrent snapshots and skips queued reads when leaving", async () => {
    listed(many(12));
    const base = vi.mocked(axios.get).getMockImplementation();
    const release = [];
    vi.mocked(axios.get).mockImplementation((url, options) => {
      if (!DETAIL.test(url)) return base(url, options);
      return new Promise((resolve) => {
        release.push(() => resolve({ data: { result: null } }));
      });
    });
    const { unmount } = renderPage();
    expect(await screen.findAllByTestId("why-list-row")).toHaveLength(12);
    await waitFor(() => expect(release).toHaveLength(4));
    release[0]();
    await waitFor(() => expect(release).toHaveLength(5));
    unmount();
    release.slice(1).forEach((answer) => answer());
    await flush();
    expect(release).toHaveLength(5);
  });

  it("does not claim an event is unexplained when older results are omitted", async () => {
    const rows = many(50);
    listed(rows);
    server.events = [KB];
    server.details = Object.fromEntries(
      rows.map((item) => [item.id, snapshot(item, { sources: [] })]),
    );
    renderPage();
    await waitFor(() => expect(detailReads("r49")).toBe(1));
    await flush();
    expect(screen.queryByRole("region", { name: UNEXPLAINED })).toBeNull();
    expect(screen.queryByText(UNEXPLAINED)).toBeNull();
    // The line counts a change no card shows: the page says where it is.
    expect(screen.getByTestId("why-list-cap")).toHaveTextContent(
      /^Showing the newest 50\. The other changes are under All changes\.$/,
    );
    await openMore();
    fireEvent.click(await screen.findByTestId("why-all-changes"));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByTestId("why-all-changes-role"),
    ).toHaveTextContent(/^Knowledge base$/);
  });

  it("says nothing about a cap below the newest 50", async () => {
    listed(many(49));
    renderPage();
    expect(await screen.findAllByTestId("why-list-row")).toHaveLength(49);
    expect(screen.queryByTestId("why-list-cap")).toBeNull();
  });

  it("says it shows only the newest 50 when the server lists 50", async () => {
    listed(many(50));
    renderPage();
    expect(await screen.findAllByTestId("why-list-row")).toHaveLength(50);
    expect(screen.getByTestId("why-list-cap")).toHaveTextContent(
      /^Showing the newest 50$/,
    );
  });
});

describe("An empty list", () => {
  it("says no change was found, and puts Explain a number in the empty state only", async () => {
    listed([]);
    renderPage();
    expect(
      await screen.findByRole("heading", {
        name: "No changes found in the last 14 days",
      }),
    ).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: "Explain a number" }),
    ).toHaveLength(1);
    expect(
      screen.queryByRole("button", { name: "Save explanation" }),
    ).toBeNull();
    expect(screen.queryByRole("heading", { level: 3 })).toBeNull();
  });

  it("opens the save dialog from Explain a number", async () => {
    listed([]);
    renderPage();
    fireEvent.click(
      await screen.findByRole("button", { name: "Explain a number" }),
    );
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByRole("combobox", { name: /Measure/ }),
    ).toBeInTheDocument();
    // Named as the button that opened it, and it starts a run: it saves
    // nothing yet.
    expect(within(dialog).getByText("Explain a number")).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: "Start" }),
    ).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Save" })).toBeNull();
  });

  it("offers Explain a number while the week's changes are still read", async () => {
    listed([]);
    server.eventsPending = true;
    renderPage();
    fireEvent.click(
      await screen.findByRole("button", { name: "Explain a number" }),
    );
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByRole("combobox", { name: /Measure/ }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No changes found in the last 14 days"),
    ).toBeNull();
  });

  it("does not call the week quiet from an answer with no list of changes", async () => {
    listed([]);
    server.eventsReply = {
      data: { status: true, result: { sources: SOURCES } },
    };
    renderPage();
    expect(
      await screen.findByRole("heading", { name: "No explanations saved yet" }),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(
        vi.mocked(axios.get).mock.calls.filter(([url]) => url === EVENTS_PATH),
      ).toHaveLength(1),
    );
    await flush();
    expect(
      screen.queryByText("No changes found in the last 14 days"),
    ).toBeNull();
    // No count either: the answer did not say how many.
    expect(screen.getByTestId("why-list-count")).toHaveTextContent(
      new RegExp(`^Last 14 days · ${windowText(allChangesWindow())}$`),
    );
  });

  it("does not call the week quiet when a part of a lane was not checked", async () => {
    listed([]);
    server.eventsReply = {
      data: {
        status: true,
        result: { sources: SOURCES, events: [], unchecked: ["speech"] },
      },
    };
    renderPage();
    expect(await screen.findByTestId("why-list-partial")).toHaveTextContent(
      /^Speech changes not checked: too much data$/,
    );
    expect(
      screen.getByRole("heading", { name: "No explanations saved yet" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No changes found in the last 14 days"),
    ).toBeNull();
  });

  it("says nothing about the week's changes when they cannot be read", async () => {
    listed([]);
    server.eventsError = { statusCode: 503 };
    renderPage();
    expect(
      await screen.findByRole("heading", { name: "No explanations saved yet" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No changes found in the last 14 days"),
    ).toBeNull();
    expect(
      screen.getAllByRole("button", { name: "Explain a number" }),
    ).toHaveLength(1);
  });
});

describe("Saving an explanation", () => {
  it("starts one on the measure and window, then opens it", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { status: true, result: { id: "e9", status: "pending" } },
    });
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const dialog = await explainFromMenu();
    expect(
      within(dialog).getByRole("combobox", { name: /Measure/ }),
    ).toHaveTextContent("Error rate");
    expect(
      within(dialog).getByRole("combobox", { name: /Window/ }),
    ).toHaveTextContent("Last 14 days");
    fireEvent.click(within(dialog).getByRole("button", { name: "Start" }));
    expect(await screen.findByText("explainer page e9")).toBeInTheDocument();
    expect(axios.post).toHaveBeenCalledWith(PATH, {
      project_id: "p1",
      metric: { type: "system_metric", id: "error_rate" },
      start: expect.any(String),
      end: expect.any(String),
      bucket: "hour",
    });
    const { start, end } = vi.mocked(axios.post).mock.calls[0][1];
    expect(Date.parse(end) - Date.parse(start)).toBe(14 * 24 * 3600 * 1000);
    // The run has only started, so the toast says so.
    expect(enqueueSnackbar).toHaveBeenCalledWith("Explanation started", {
      variant: "success",
    });
  });

  it("starts one on the measure and window picked in the dialog", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { status: true, result: { id: "e9", status: "pending" } },
    });
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const dialog = await explainFromMenu();
    // Taken before a menu opens: an open menu hides the dialog from roles.
    const measure = within(dialog).getByRole("combobox", { name: /Measure/ });
    const span = within(dialog).getByRole("combobox", { name: /Window/ });
    const save = within(dialog).getByRole("button", { name: "Start" });
    fireEvent.mouseDown(measure);
    fireEvent.click(await screen.findByRole("option", { name: "Cost" }));
    fireEvent.mouseDown(span);
    fireEvent.click(await screen.findByRole("option", { name: "Last 7 days" }));
    await waitFor(() => expect(measure).toHaveTextContent("Cost"));
    expect(span).toHaveTextContent("Last 7 days");
    fireEvent.click(save);
    expect(await screen.findByText("explainer page e9")).toBeInTheDocument();
    expect(axios.post).toHaveBeenCalledTimes(1);
    const [path, body] = vi.mocked(axios.post).mock.calls[0];
    expect(path).toBe(PATH);
    expect(body).toMatchObject({
      project_id: "p1",
      metric: { type: "system_metric", id: "cost" },
      bucket: "hour",
    });
    expect(Date.parse(body.end) - Date.parse(body.start)).toBe(
      7 * 24 * 3600 * 1000,
    );
  });

  it("says the start failed when the server sends no explanation back", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { status: true, result: null },
    });
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const dialog = await explainFromMenu();
    fireEvent.click(within(dialog).getByRole("button", { name: "Start" }));
    expect(
      await within(dialog).findByTestId("why-save-error"),
    ).toHaveTextContent("The explanation could not be started.");
    expect(screen.queryByText(/explainer page/)).toBeNull();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("says the start failed when the request fails without a reason", async () => {
    vi.mocked(axios.post).mockRejectedValue({ statusCode: 400 });
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const dialog = await explainFromMenu();
    fireEvent.click(within(dialog).getByRole("button", { name: "Start" }));
    expect(
      await within(dialog).findByTestId("why-save-error"),
    ).toHaveTextContent("The explanation could not be started.");
    expect(screen.queryByText(/explainer page/)).toBeNull();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("says why a start was refused, and stays on the list", async () => {
    vi.mocked(axios.post).mockRejectedValue({
      statusCode: 429,
      result: "Too many explanations this hour. Try again later.",
    });
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const dialog = await explainFromMenu();
    fireEvent.click(within(dialog).getByRole("button", { name: "Start" }));
    expect(
      await within(dialog).findByTestId("why-save-error"),
    ).toHaveTextContent("Too many explanations this hour. Try again later.");
    expect(screen.queryByText(/explainer page/)).toBeNull();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("shows an error, not a crash, while the start path is not contracted", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    uncontracted();
    const dialog = await explainFromMenu();
    fireEvent.click(within(dialog).getByRole("button", { name: "Start" }));
    expect(
      await within(dialog).findByTestId("why-save-error"),
    ).toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();
  });
});

describe("A Viewer", () => {
  beforeEach(() => {
    state.role = "workspace_viewer";
  });

  it("cannot start an explanation, and is told why", async () => {
    renderPage();
    await screen.findAllByTestId("why-list-row");
    const menu = await openMore();
    const explain = within(menu).getByRole("menuitem", {
      name: /^Explain a number/,
    });
    expect(explain).toHaveAttribute("aria-disabled", "true");
    // The reason is in the item itself, with no hover needed.
    expect(explain).toHaveTextContent(
      "Viewers can read results but can't start runs.",
    );
    fireEvent.click(explain);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("keeps the empty state button's name on the focusable wrapper", async () => {
    listed([]);
    renderPage();
    await screen.findByRole("heading", {
      name: "No changes found in the last 14 days",
    });
    // The reason describes the wrapper; it does not rename it.
    expect(screen.getByTestId("why-save-locked")).not.toHaveAttribute(
      "aria-label",
    );
    fireEvent.mouseOver(screen.getByTestId("why-save-locked"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Viewers can read results but can't start runs.",
    );
  });

  it("cannot explain a number from the empty state either", async () => {
    listed([]);
    renderPage();
    await screen.findByRole("heading", {
      name: "No changes found in the last 14 days",
    });
    const explain = screen.getByRole("button", { name: "Explain a number" });
    expect(explain).toBeDisabled();
    fireEvent.click(explain);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("can still read the list", async () => {
    renderPage();
    expect(await screen.findAllByTestId("why-list-row")).toHaveLength(4);
  });
});

describe("Word caps", () => {
  beforeEach(() => {
    server.events = EVENTS;
  });

  it("keeps the count line, titles and buttons short", async () => {
    renderPage();
    await screen.findByRole("region", { name: UNEXPLAINED });
    await waitFor(() =>
      expect(screen.getByTestId("why-list-count")).toHaveTextContent(
        /^4 changes · .* · 2 moved a number$/,
      ),
    );
    // As short as the design's line: "11 changes · Nov 18 – Dec 1 · 3 moved
    // your numbers".
    expect(
      countWords(screen.getByTestId("why-list-count").textContent),
    ).toBeLessThanOrEqual(10);
    Object.values(GROUP_TITLE).forEach((title) =>
      expect(countWords(title)).toBeLessThanOrEqual(6),
    );
    expect(countWords("What changed")).toBeLessThanOrEqual(6);
    screen
      .getAllByRole("button")
      .forEach((button) =>
        expect(countWords(button.textContent)).toBeLessThanOrEqual(3),
      );
    screen
      .getAllByTestId("why-row-line")
      .forEach((line) =>
        expect(countWords(line.textContent)).toBeLessThanOrEqual(10),
      );
  });
});

describe("States", () => {
  // ErrorState draws its title as text, not as a heading.
  it.each([
    ["loading", () => screen.getByRole("progressbar")],
    ["error", () => screen.getByText("Could not load change explanations")],
    [
      "empty",
      () =>
        screen.getByRole("heading", {
          name: "No changes found in the last 14 days",
        }),
    ],
  ])("previews ?state=%s without reading", (preview, find) => {
    renderPage(`${URL}?state=${preview}`);
    expect(find()).toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("says where changes come from when there are none, naming the project", () => {
    renderPage(`${URL}?state=empty`);
    expect(
      screen.getByText(
        "Changes come from Prompts, span attributes and markers you send from CI.",
      ),
    ).toBeInTheDocument();
    expect(noChangesTitle("Support bot")).toBe(
      "No changes found in Support bot in the last 14 days",
    );
    expect(noChangesTitle(" ")).toBe("No changes found in the last 14 days");
  });

  it("shows the error, not a crash, while the list path is not contracted", async () => {
    uncontracted();
    renderPage();
    expect(
      await screen.findByText("Could not load change explanations"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it("keeps the rows when a later read fails, and offers a retry", async () => {
    const { client } = renderPage();
    expect(await screen.findAllByTestId("why-list-row")).toHaveLength(4);
    server.listError = { statusCode: 500 };
    await act(async () => {
      await client.refetchQueries();
    });
    expect(await screen.findByTestId("why-list-stale")).toHaveTextContent(
      "Could not refresh this list",
    );
    expect(screen.getAllByTestId("why-list-row")).toHaveLength(4);
    expect(screen.queryByText("Could not load change explanations")).toBeNull();
    expect(
      within(screen.getByTestId("why-list-stale")).getByRole("button", {
        name: "Retry",
      }),
    ).toBeInTheDocument();
  });

  it("drops the rows when a later read says the project is gone", async () => {
    const { client } = renderPage();
    expect(await screen.findAllByTestId("why-list-row")).toHaveLength(4);
    server.listError = { statusCode: 403 };
    await act(async () => {
      await client.refetchQueries();
    });
    expect(
      await screen.findByText(
        "This project doesn't exist or you don't have access",
      ),
    ).toBeInTheDocument();
    expect(screen.queryAllByTestId("why-list-row")).toHaveLength(0);
    expect(screen.queryByTestId("why-list-stale")).toBeNull();
  });

  it("keeps the empty state when a later read fails, with the note", async () => {
    listed([]);
    const { client } = renderPage();
    await screen.findByRole("heading", {
      name: "No changes found in the last 14 days",
    });
    server.listError = { statusCode: 500 };
    await act(async () => {
      await client.refetchQueries();
    });
    expect(await screen.findByTestId("why-list-stale")).toBeInTheDocument();
    expect(
      screen.getByRole("heading", {
        name: "No changes found in the last 14 days",
      }),
    ).toBeInTheDocument();
  });

  it.each([
    [404, "This project doesn't exist or you don't have access"],
    [403, "This project doesn't exist or you don't have access"],
    [402, "Insights is not in your organization's plan or license"],
  ])("explains a read refused with %s, with no retry", async (code, title) => {
    server.listError = { statusCode: code };
    renderPage();
    expect(await screen.findByText(title)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  // A return visit: the list is kept from before, its snapshots are not.
  const keptList = () => {
    const client = newClient();
    client.setQueryData(whyListKeys.list("p1"), [ROWS[0]]);
    return client;
  };

  it.each([
    ["the flag is off", () => setWhyExplainerOverride(false)],
    ["the Topics flag is off", () => setTopicsTabOverride(false)],
  ])("goes to the 404 and reads nothing when %s", async (_label, turnOff) => {
    turnOff();
    renderPage(URL, keptList());
    expect(await screen.findByText("not found page")).toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("reads the kept list's snapshot once the flag is on", async () => {
    renderPage(URL, keptList());
    expect(await screen.findByTestId("why-card-delta")).toHaveTextContent(
      /^7% ↑5$/,
    );
    expect(detailReads("a")).toBe(1);
  });
});
