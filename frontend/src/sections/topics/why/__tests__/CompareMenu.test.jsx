import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useParams,
} from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

// Only the transport is mocked: paths go through the real apiPath, which
// refuses one the generated contract does not list.
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
// Topics answers the project's reads, so a topic's controls are menus; its
// settings are not read here.
vi.mock(
  "src/sections/topics/explore/api/configApi",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useTopicsConfig: () => ({
      data: { status: "live", lenses: [] },
      isLoading: false,
    }),
  }),
);

import axios from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import ScopeMenus from "../ScopeMenus";
import { compareTip, compareValue } from "../CompareMenu";
import {
  baselineWord,
  changeDayWindows,
  comparedMarkerId,
  explanationRequest,
  filterText,
  openedFiltered,
  recentMarkers,
  scopeFilters,
  shownPreviousDays,
} from "../whyApi";
import {
  RELEASE_COMPARE,
  SCOPE_FILTERS,
  comparedExplanation,
  explanation,
  noiseExplanation,
  scopedExplanation,
} from "./whyFixtures";

const theme = createTheme({ palette: palette("light") });
const DAY_MS = 24 * 60 * 60 * 1000;
const daysAgo = (days) => new Date(Date.now() - days * DAY_MS).toISOString();

const marker = (id, name, at) => ({
  id,
  project_id: "p1",
  kind: "release",
  name,
  at,
  source: "api",
  metadata: {},
  created_at: at,
});

function Opened() {
  const { explanationId } = useParams();
  const location = useLocation();
  return (
    <div>
      <div>{`opened ${explanationId}`}</div>
      <pre data-testid="opened-state">{JSON.stringify(location.state)}</pre>
    </div>
  );
}

// Where the page the menu is on was opened from.
const ORIGIN = {
  from: "observe-graph",
  sourceProjectId: "p1",
  filters: [{ key: "attr:language", op: "eq", value: "Spanish" }],
};

function menuTree({ client, role, projectId, saved }) {
  return (
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ authenticated: true, role }}>
          <MemoryRouter initialEntries={[{ pathname: "/here", state: ORIGIN }]}>
            <Routes>
              <Route
                path="/here"
                element={
                  <ScopeMenus
                    explanation={saved}
                    projectId={projectId}
                    onAddMarker={vi.fn()}
                  />
                }
              />
              <Route
                path="/dashboard/insights/:observeId/reports/why/:explanationId"
                element={<Opened />}
              />
            </Routes>
          </MemoryRouter>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>
  );
}

// `moveTo` shows the menu for another project's explanation, as the page
// does when the user opens one.
function renderMenu(role = "Member", saved = explanation()) {
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  const view = render(menuTree({ client, role, projectId: "p1", saved }));
  const moveTo = (projectId, saved) =>
    view.rerender(menuTree({ client, role, projectId, saved }));
  return { ...view, moveTo };
}

// A POST that answers only when the test says so.
function heldPost() {
  const held = {};
  vi.mocked(axios.post).mockReturnValue(
    new Promise((resolve, reject) => {
      held.resolve = resolve;
      held.reject = reject;
    }),
  );
  return held;
}

// Lets a held POST's answer run all the way through before asserting what
// it did not do.
async function settle(answer) {
  await act(async () => {
    answer();
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

// Named by what it compares now: "Compare When it started: Nov 25".
const compareButton = () => screen.getByRole("button", { name: /^Compare / });
// The state the page a start opened was given.
const openedState = () =>
  JSON.parse(screen.getByTestId("opened-state").textContent);

beforeEach(() => {
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.post).mockReset();
  vi.mocked(enqueueSnackbar).mockClear();
});

describe("Compare, before a release", () => {
  it("lists releases and starts the comparison before the chosen one", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: {
        result: {
          markers: [
            marker("m1", "v1.4.2", daysAgo(2)),
            marker("m0", "v1.3.0", daysAgo(40)),
          ],
        },
      },
    });
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e2", status: "pending" } },
    });
    renderMenu();
    // Nothing is read until the menu opens.
    expect(axios.get).not.toHaveBeenCalled();
    fireEvent.click(compareButton());
    const item = await screen.findByRole("menuitem", {
      name: /^Before v1\.4\.2/,
    });
    // Asks for the recent list only; the default list stays the full one.
    expect(axios.get).toHaveBeenCalledWith("/tracer/why/markers/", {
      params: { project_id: "p1", recent: 1 },
      signal: expect.anything(),
      // The menu says a refusal itself.
      upgradeRefusalHandled: true,
    });
    // Older than 30 days: not offered.
    expect(
      screen.queryByRole("menuitem", { name: /^Before v1\.3\.0/ }),
    ).toBeNull();

    fireEvent.click(item);
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledWith("/tracer/why/explanations/", {
      project_id: "p1",
      metric: {
        type: "eval_metric",
        id: "7d9f3c1e-0000-4000-8000-000000000001",
      },
      start: "2026-11-18T00:00:00+00:00",
      end: "2026-12-02T00:00:00+00:00",
      bucket: "hour",
      compare: "before_marker",
      marker_id: "m1",
    });
    expect(await screen.findByText("opened e2")).toBeInTheDocument();
  });

  it("says so when there are no recent releases", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [] } },
    });
    renderMenu();
    fireEvent.click(compareButton());
    expect(
      await screen.findByText("No releases in the last 30 days"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Add a release marker" }),
    ).toBeInTheDocument();
  });

  it("is not offered to a viewer, who can't start an explanation", () => {
    renderMenu("Viewer");
    expect(compareButton()).toBeDisabled();
  });

  it("names what it compares now, with the days either side on hover", async () => {
    renderMenu();
    const button = compareButton();
    expect(button).toHaveAccessibleName("Compare When it started: Nov 25");
    expect(button).toHaveTextContent(/^Compare When it started: Nov 25$/);
    fireEvent.mouseOver(button);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Changed Nov 24, 22:00 UTC · Before Nov 18–24 · After Nov 25–Dec 1",
    );
  });

  it("offers the 10 newest past releases from one read", async () => {
    const hourAhead = new Date(Date.now() + 60 * 60 * 1000).toISOString();
    vi.mocked(axios.get).mockResolvedValue({
      data: {
        result: {
          markers: [
            marker("next", "r-next", hourAhead),
            ...Array.from({ length: 12 }, (_, i) =>
              marker(`m${i}`, `r${i}`, daysAgo(i + 1)),
            ),
            marker("old", "r-old", daysAgo(31)),
          ],
        },
      },
    });
    renderMenu();
    fireEvent.click(compareButton());
    const rows = await screen.findAllByRole("menuitem", { name: /^Before / });
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(rows).toHaveLength(10);
    expect(rows[0]).toHaveTextContent(/^Before r0/);
    expect(rows[9]).toHaveTextContent(/^Before r9/);
    for (const name of [/^Before r1[01]/, /^Before r-next/, /^Before r-old/]) {
      expect(screen.queryByRole("menuitem", { name })).toBeNull();
    }
  });

  it("neither opens nor reports a comparison that answers after the user moved on", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [marker("m1", "v1.4.2", daysAgo(2))] } },
    });
    const post = heldPost();
    const { moveTo } = renderMenu();
    fireEvent.click(compareButton());
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /^Before v1\.4\.2/ }),
    );
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(compareButton()).toBeDisabled();
    // Measure waits for the same start, so it cannot open a second one.
    const measure = screen.getByTestId("why-scope-measure");
    expect(measure).toBeDisabled();
    fireEvent.click(measure);
    expect(screen.queryByRole("menu")).toBeNull();
    expect(axios.post).toHaveBeenCalledTimes(1);

    moveTo("p2", explanation({ id: "e9", project_id: "p2" }));
    await settle(() =>
      post.resolve({ data: { result: { id: "e2", status: "pending" } } }),
    );
    expect(compareButton()).toBeEnabled();
    expect(screen.getByTestId("why-scope-measure")).toBeEnabled();
    expect(screen.queryByText("opened e2")).toBeNull();
  });

  it("drops a pending comparison after the user leaves and comes back", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [marker("m1", "v1.4.2", daysAgo(2))] } },
    });
    const post = heldPost();
    const { moveTo } = renderMenu();
    fireEvent.click(compareButton());
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /^Before v1\.4\.2/ }),
    );
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(compareButton()).toBeDisabled();

    // Another explanation can start its own comparison at once.
    moveTo("p2", explanation({ id: "e9", project_id: "p2" }));
    expect(compareButton()).toBeEnabled();
    // Back to the first: the comparison left behind is not resumed.
    moveTo("p1", explanation());
    expect(compareButton()).toBeEnabled();

    await settle(() =>
      post.resolve({ data: { result: { id: "e2", status: "pending" } } }),
    );
    expect(screen.queryByText("opened e2")).toBeNull();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(compareButton()).toBeEnabled();
  });

  it("says nothing of a failed comparison once the user has moved on", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [marker("m1", "v1.4.2", daysAgo(2))] } },
    });
    const post = heldPost();
    const { moveTo } = renderMenu();
    fireEvent.click(compareButton());
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /^Before v1\.4\.2/ }),
    );
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));

    moveTo("p2", explanation({ id: "e9", project_id: "p2" }));
    await settle(() => post.reject(new Error("Network Error")));
    expect(compareButton()).toBeEnabled();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });
});

describe("When it started", () => {
  it("is what an explanation found in the series compares, so it starts nothing", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [] } },
    });
    renderMenu();
    fireEvent.click(compareButton());
    const auto = await screen.findByTestId("why-compare-auto");
    expect(auto).toHaveTextContent(/^When it started/);
    expect(auto).toHaveClass("Mui-selected");
    fireEvent.click(auto);
    await settle(() => {});
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("asks a comparison around a release again over its window, and keeps the way back", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [marker("m1", "v1.4.2", daysAgo(2))] } },
    });
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e2", status: "pending" } },
    });
    renderMenu("Member", comparedExplanation());
    fireEvent.click(compareButton());
    const auto = await screen.findByTestId("why-compare-auto");
    expect(auto).not.toHaveClass("Mui-selected");
    expect(
      await screen.findByRole("menuitem", { name: /^Before v1\.4\.2/ }),
    ).toHaveClass("Mui-selected");
    fireEvent.click(auto);
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    // The saved window, with the change found in the series: no compare.
    expect(axios.post).toHaveBeenCalledWith("/tracer/why/explanations/", {
      project_id: "p1",
      metric: {
        type: "eval_metric",
        id: "7d9f3c1e-0000-4000-8000-000000000001",
      },
      start: RELEASE_COMPARE.before.start,
      end: RELEASE_COMPARE.after.end,
      bucket: "hour",
    });
    expect(await screen.findByText("opened e2")).toBeInTheDocument();
    expect(openedState()).toEqual({
      ...ORIGIN,
      subject: { topic: false, name: "Task completion", lens: null },
    });
  });

  it("passes on the way back after a release is picked too", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [marker("m1", "v1.4.2", daysAgo(2))] } },
    });
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e2", status: "pending" } },
    });
    renderMenu();
    fireEvent.click(compareButton());
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /^Before v1\.4\.2/ }),
    );
    expect(await screen.findByText("opened e2")).toBeInTheDocument();
    expect(openedState()).toMatchObject(ORIGIN);
  });
});

describe("Previous 7 days", () => {
  // Asked as the last 7 days of the window against the 7 before them.
  const lastWeek = () => {
    const base = explanation();
    return explanation({
      request: {
        ...base.request,
        window: { ...base.request.window, start: "2026-11-18T00:00:00.000Z" },
        split_at: "2026-11-25T00:00:00.000Z",
      },
    });
  };

  it("names the days either side of each choice", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [] } },
    });
    renderMenu();
    fireEvent.click(compareButton());
    const auto = await screen.findByTestId("why-compare-auto");
    expect(auto).toHaveTextContent(
      "When it startedFound for you · Before Nov 18–24 · After Nov 25–Dec 1",
    );
    // The series' points run Nov 23–26: each side names the days it reads.
    const previous = screen.getByTestId("why-compare-previous");
    expect(previous).toHaveTextContent(
      "Previous 7 daysBefore Nov 23–24 · After Nov 25–26",
    );
    expect(previous).not.toHaveClass("Mui-selected");
  });

  it("reads the last 7 days in place, keeping the answer, and goes back", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [] } },
    });
    renderMenu();
    fireEvent.click(compareButton());
    fireEvent.click(await screen.findByTestId("why-compare-previous"));
    // No new explanation: the same answer, read over other days at once.
    await settle(() => {});
    expect(axios.post).not.toHaveBeenCalled();
    expect(compareButton()).toHaveTextContent(/^Compare Previous 7 days$/);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Comparing the last 7 days with the 7 before: Before Nov 23–24 · After Nov 25–26. The explanation still uses the day it started, Nov 25.",
      { variant: "info" },
    );
    fireEvent.click(compareButton());
    expect(await screen.findByTestId("why-compare-previous")).toHaveClass(
      "Mui-selected",
    );
    // Back to the change found: still nothing starts.
    fireEvent.click(screen.getByTestId("why-compare-auto"));
    await settle(() => {});
    expect(axios.post).not.toHaveBeenCalled();
    expect(compareButton()).toHaveTextContent(
      /^Compare When it started: Nov 25$/,
    );
    expect(enqueueSnackbar).toHaveBeenLastCalledWith(
      "Comparing from the day it started, Nov 25.",
      { variant: "info" },
    );
  });

  it("reads the last 7 days in place from the page's address", () => {
    const saved = explanation();
    const shown = shownPreviousDays(saved, "previous");
    expect(shown).toMatchObject({ before: 91.5, after: 62.5, delta: -29 });
    expect(shown.windows).toEqual({ before: "Nov 23–24", after: "Nov 25–26" });
    expect(compareValue(saved, "previous")).toBe("Previous 7 days");
    expect(compareValue(saved)).toBe("When it started: Nov 25");
    expect(compareTip(saved, "previous")).toBe(
      "Before Nov 23–24 · After Nov 25–26 · Explained from when it started, Nov 25",
    );
    // Not a change found in the series: nothing to read in place.
    expect(shownPreviousDays(noiseExplanation(), "previous")).toBeNull();
    expect(shownPreviousDays(saved, "other")).toBeNull();
  });

  it("names what a last-7-days explanation compares, and goes back to when it started", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [] } },
    });
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e3", status: "pending" } },
    });
    expect(compareValue(lastWeek())).toBe("Previous 7 days");
    renderMenu("Member", lastWeek());
    expect(compareButton()).toHaveTextContent(/^Compare Previous 7 days$/);
    fireEvent.click(compareButton());
    const previous = await screen.findByTestId("why-compare-previous");
    expect(previous).toHaveClass("Mui-selected");
    // Picking what it compares already starts nothing.
    fireEvent.click(previous);
    await settle(() => {});
    expect(axios.post).not.toHaveBeenCalled();
    fireEvent.click(compareButton());
    fireEvent.click(await screen.findByTestId("why-compare-auto"));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    // The change found in the series again: no split.
    expect(vi.mocked(axios.post).mock.calls[0][1]).not.toHaveProperty(
      "split_at",
    );
    expect(await screen.findByText("opened e3")).toBeInTheDocument();
  });
});

describe("Compare, for a topic", () => {
  const TOPIC_ID = "11111111-0000-4000-8000-000000000001";
  const topicExplanation = ({ metric = {}, scope = {} } = {}) => {
    const base = explanation();
    const asked = {
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: TOPIC_ID,
      lens: "want",
      name: "Refund status",
      ...metric,
    };
    return explanation({
      metric: asked,
      request: {
        ...base.request,
        metric: asked,
        window: { ...base.request.window, bucket: "day" },
        scope: { topic_id: TOPIC_ID, lens: "want", ...scope },
      },
    });
  };

  it("asks the same topic around the picked release, with one side's length", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [marker("m1", "v1.4.2", daysAgo(2))] } },
    });
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e2", status: "pending" } },
    });
    const saved = topicExplanation();
    saved.request.compare = { ...RELEASE_COMPARE, marker_id: "m0" };
    renderMenu("Member", saved);
    fireEvent.click(compareButton());
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /^Before v1\.4\.2/ }),
    );
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledWith("/tracer/why/explanations/", {
      project_id: "p1",
      metric: {
        type: "topic_measure",
        id: "resolution_rate",
        topic_id: TOPIC_ID,
        lens: "want",
      },
      start: RELEASE_COMPARE.before.start,
      end: RELEASE_COMPARE.before.end,
      bucket: "day",
      compare: "before_marker",
      marker_id: "m1",
    });
  });

  it("asks a month against the one before when it started, over days the server reads", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [] } },
    });
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e7", status: "pending" } },
    });
    const saved = topicExplanation();
    Object.assign(saved.request, {
      window: {
        start: "2026-10-03T10:00:00.000Z",
        end: "2026-12-02T10:00:00.000Z",
        bucket: "day",
      },
      split_at: "2026-11-02T10:00:00.000Z",
    });
    renderMenu("Member", saved);
    expect(compareButton()).toHaveTextContent(/^Compare Previous 30 days$/);
    fireEvent.click(compareButton());
    const auto = await screen.findByTestId("why-compare-auto");
    expect(auto).not.toHaveClass("Mui-selected");
    fireEvent.click(auto);
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [, body] = vi.mocked(axios.post).mock.calls[0];
    // 42 days, the longest it looks for a change in, and no split.
    expect(body).toMatchObject({
      start: "2026-10-21T10:00:00.000Z",
      end: "2026-12-02T10:00:00.000Z",
    });
    expect(body).not.toHaveProperty("split_at");
  });

  it("asks the same topic as two groups of its sessions", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [] } },
    });
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e6", status: "pending" } },
    });
    renderMenu("Member", topicExplanation());
    fireEvent.click(compareButton());
    fireEvent.click(await screen.findByTestId("why-compare-groups"));
    fireEvent.change(await screen.findByTestId("why-compare-groups-key"), {
      target: { value: "language" },
    });
    fireEvent.change(screen.getByTestId("why-compare-groups-a"), {
      target: { value: "Spanish" },
    });
    fireEvent.change(screen.getByTestId("why-compare-groups-b"), {
      target: { value: "English" },
    });
    fireEvent.click(screen.getByTestId("why-compare-groups-go"));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    // The topic and its lens stay: only a topic's gap is split by lane.
    expect(axios.post).toHaveBeenCalledWith("/tracer/why/explanations/", {
      project_id: "p1",
      metric: {
        type: "topic_measure",
        id: "resolution_rate",
        topic_id: TOPIC_ID,
        lens: "want",
      },
      start: "2026-11-18T00:00:00+00:00",
      end: "2026-12-02T00:00:00+00:00",
      bucket: "day",
      compare: "groups",
      split: { key: "attr:language", a: "Spanish", b: "English" },
    });
  });

  it.each([
    [
      "a filtered topic",
      { scope: { filter_count: 1 } },
      "Release comparisons work without filters",
    ],
    [
      "a report sample",
      { metric: { run_id: "r1" } },
      "A report sample keeps its own days",
    ],
  ])("is off for %s, and says why", async (_label, options, reason) => {
    renderMenu("Member", topicExplanation(options));
    expect(compareButton()).toBeDisabled();
    fireEvent.click(compareButton());
    expect(screen.queryByRole("menu")).toBeNull();
    fireEvent.mouseOver(compareButton().parentElement);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(reason);
    // No release is read for it (the Scope's topics are read as the page
    // opens, for its own list).
    const reads = vi.mocked(axios.get).mock.calls.map(([path]) => path);
    expect(reads.filter((path) => String(path).includes("markers"))).toEqual(
      [],
    );
  });
});

describe("explanationRequest", () => {
  it("asks the saved question again, without compare by default", () => {
    const body = explanationRequest(explanation());
    expect(body).toEqual({
      project_id: "p1",
      metric: {
        type: "eval_metric",
        id: "7d9f3c1e-0000-4000-8000-000000000001",
      },
      start: "2026-11-18T00:00:00+00:00",
      end: "2026-12-02T00:00:00+00:00",
      bucket: "hour",
    });
    expect(body).not.toHaveProperty("compare");
    expect(body).not.toHaveProperty("marker_id");
  });

  it("asks a comparison again with one side's length, not both", () => {
    const body = explanationRequest(comparedExplanation(), { markerId: "m1" });
    expect(body).toEqual({
      project_id: "p1",
      metric: {
        type: "eval_metric",
        id: "7d9f3c1e-0000-4000-8000-000000000001",
      },
      start: RELEASE_COMPARE.before.start,
      end: RELEASE_COMPARE.before.end,
      bucket: "hour",
      compare: "before_marker",
      marker_id: "m1",
    });
  });

  it("asks a scoped question again inside the same filters", () => {
    const body = explanationRequest(scopedExplanation(), { markerId: "m1" });
    expect(body.scope).toEqual({ filters: SCOPE_FILTERS });
    expect(body.metric).toEqual({ type: "system_metric", id: "error_rate" });
    expect(body.compare).toBe("before_marker");
  });

  it("leaves out filters the page cannot read", () => {
    const saved = scopedExplanation();
    saved.request.scope.filters = [
      ...SCOPE_FILTERS,
      { key: "language", op: "eq", value: "x" },
      { key: "attr:", op: "eq", value: "x" },
      { key: "attr:tier", op: "contains", value: "x" },
      { key: "attr:tier", op: "eq", value: 3 },
      null,
    ];
    expect(scopeFilters(saved)).toEqual(SCOPE_FILTERS);
    expect(explanationRequest(saved).scope).toEqual({ filters: SCOPE_FILTERS });
    saved.request.scope.filters = [null];
    expect(explanationRequest(saved)).not.toHaveProperty("scope");
  });
});

describe("Scope words", () => {
  it("names a filter by its attribute, or the service", () => {
    expect(filterText(SCOPE_FILTERS[0])).toBe("Language is Spanish");
    expect(filterText(SCOPE_FILTERS[1])).toBe("Service is checkout");
  });

  it("counts the page as opened filtered only with a non-empty filter list", () => {
    expect(openedFiltered({ filters: [{ key: "attr:a" }] })).toBe(true);
    expect(openedFiltered({ filters: [] })).toBe(false);
    expect(openedFiltered({ filters: "x" })).toBe(false);
    expect(openedFiltered(null)).toBe(false);
    expect(openedFiltered(undefined)).toBe(false);
  });
});

describe("A saved comparison", () => {
  it("names the release it was compared against", () => {
    expect(comparedMarkerId(comparedExplanation())).toBe("m1");
    expect(comparedMarkerId(explanation())).toBeNull();
  });

  it("says what it was read against, from its sources", () => {
    expect(baselineWord(comparedExplanation())).toBe(
      "Before and after v1.4.2; fewer than four weeks before it, so no same-weekday baseline",
    );
    expect(baselineWord(explanation())).toBe("");
  });

  it("names the release when its sources have no baseline row", () => {
    const saved = comparedExplanation();
    saved.result.sources = saved.result.sources.filter(
      (source) => source.source !== "baseline",
    );
    expect(baselineWord(saved)).toBe("Before and after v1.4.2");
  });
});

describe("What Compare names", () => {
  it("names the first day after a change found in the series", () => {
    expect(compareValue(explanation())).toBe("When it started: Nov 25");
    expect(compareTip(explanation())).toBe(
      "Changed Nov 24, 22:00 UTC · Before Nov 18–24 · After Nov 25–Dec 1",
    );
  });

  it("names the onset's own day for an hourly change early in a day", () => {
    // The tooltip says Changed Nov 24, 04:00 UTC: the chip says Nov 24,
    // not the first whole day after it.
    const early = explanation();
    early.result.change.onset = {
      ...early.result.change.onset,
      t: "2026-11-24T04:00:00+00:00",
    };
    expect(compareValue(early)).toBe("When it started: Nov 24");
    expect(compareTip(early)).toMatch(/^Changed Nov 24, 04:00 UTC · /);
    // A daily chart steps on the first after day, and names it.
    early.request.window = { ...early.request.window, bucket: "day" };
    expect(compareValue(early)).toBe(
      `When it started: ${changeDayWindows(early).after.split("–")[0]}`,
    );
  });

  it("names the release a saved comparison was read around", () => {
    expect(compareValue(comparedExplanation())).toBe("Before v1.4.2");
    const unnamed = comparedExplanation();
    unnamed.request.compare = { ...RELEASE_COMPARE, name: "" };
    expect(compareValue(unnamed)).toBe("Before a release");
  });

  it("says Normal range when nothing moved and a range was read", () => {
    expect(compareValue(noiseExplanation())).toBe("Normal range");
    expect(compareTip(noiseExplanation())).toBe(
      "The last point against its normal range, Nov 18–Dec 1",
    );
  });

  it("names the whole window, to its last day, when nothing moved and no range was read", () => {
    const bandless = noiseExplanation();
    bandless.result.change.normal_band = { lo: null, hi: null };
    expect(compareValue(bandless)).toBe("Nov 18–Dec 1");
    expect(compareTip(bandless)).toBe("The whole window, Nov 18–Dec 1");
  });
});

describe("Custom", () => {
  it("compares the days before a picked day with the days from it", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [] } },
    });
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e4", status: "pending" } },
    });
    renderMenu();
    fireEvent.click(compareButton());
    fireEvent.click(await screen.findByTestId("why-compare-custom"));
    const field = await screen.findByTestId("why-compare-custom-day");
    // Each side keeps three whole days, as the server needs to compare
    // them: the window holds Nov 18 to Dec 1.
    expect(field).toHaveAttribute("min", "2026-11-21");
    expect(field).toHaveAttribute("max", "2026-11-29");
    fireEvent.change(field, { target: { value: "2026-11-25" } });
    fireEvent.click(screen.getByRole("button", { name: "Compare" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(vi.mocked(axios.post).mock.calls[0][1]).toMatchObject({
      start: "2026-11-18T00:00:00+00:00",
      end: "2026-12-02T00:00:00+00:00",
      split_at: "2026-11-25T00:00:00.000Z",
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Comparing the days before Nov 25 with the days from it.",
      { variant: "info" },
    );
  });

  it("names a custom comparison by its day", () => {
    const base = explanation();
    const custom = explanation({
      request: { ...base.request, split_at: "2026-11-22T00:00:00.000Z" },
    });
    expect(compareValue(custom)).toBe("Custom: Nov 22");
  });

  it("names the days a topic's range was set against", () => {
    const base = explanation();
    const across = (start, split_at, end, before_end) =>
      compareValue(
        explanation({
          request: {
            ...base.request,
            metric: { type: "topic_measure", id: "resolution_rate" },
            window: { ...base.request.window, start, end },
            split_at,
            before_end,
          },
        }),
      );
    // Today against the same day last week, though it starts at a midnight.
    expect(
      across(
        "2026-11-25T00:00:00Z",
        "2026-12-02T00:00:00Z",
        "2026-12-02T15:00:00Z",
        "2026-11-25T15:00:00Z",
      ),
    ).toBe("Same day last week");
    expect(
      across(
        "2026-10-03T10:00:00Z",
        "2026-11-02T10:00:00Z",
        "2026-12-02T10:00:00Z",
      ),
    ).toBe("Previous 30 days");
    expect(
      across(
        "2026-11-24T10:00:00Z",
        "2026-12-01T10:00:00Z",
        "2026-12-02T10:00:00Z",
      ),
    ).toBe("The 7 days before");
  });
});

describe("Two groups", () => {
  const SPLIT = { key: "attr:language", a: "Spanish", b: "English" };
  const errors = () => {
    const base = explanation();
    return explanation({
      request: {
        ...base.request,
        metric: { type: "system_metric", id: "error_rate" },
      },
    });
  };
  const grouped = () => {
    const base = errors();
    return {
      ...base,
      request: { ...base.request, compare: { mode: "groups" }, split: SPLIT },
    };
  };

  it("compares one group of sessions with another over the same days", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [] } },
    });
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e5", status: "pending" } },
    });
    renderMenu("Member", errors());
    fireEvent.click(compareButton());
    fireEvent.click(await screen.findByTestId("why-compare-groups"));
    const go = await screen.findByTestId("why-compare-groups-go");
    // Off until two different groups of one attribute are typed.
    expect(go).toBeDisabled();
    fireEvent.change(screen.getByTestId("why-compare-groups-key"), {
      target: { value: "language" },
    });
    fireEvent.change(screen.getByTestId("why-compare-groups-a"), {
      target: { value: "Spanish" },
    });
    fireEvent.change(screen.getByTestId("why-compare-groups-b"), {
      target: { value: "spanish" },
    });
    expect(go).toBeDisabled();
    fireEvent.change(screen.getByTestId("why-compare-groups-b"), {
      target: { value: "English" },
    });
    expect(go).toBeEnabled();
    fireEvent.click(go);
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledWith("/tracer/why/explanations/", {
      project_id: "p1",
      metric: { type: "system_metric", id: "error_rate" },
      start: "2026-11-18T00:00:00+00:00",
      end: "2026-12-02T00:00:00+00:00",
      bucket: "hour",
      compare: "groups",
      split: SPLIT,
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Comparing Spanish with English over the same days.",
      { variant: "info" },
    );
    expect(await screen.findByText("opened e5")).toBeInTheDocument();
  });

  it("is not offered for an eval, which the server cannot split", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [] } },
    });
    renderMenu();
    fireEvent.click(compareButton());
    await screen.findByTestId("why-compare-auto");
    expect(screen.queryByTestId("why-compare-groups")).toBeNull();
  });

  it("names the two groups it compares, with their days on hover", () => {
    expect(compareValue(grouped())).toBe("Spanish vs English");
    expect(compareTip(grouped())).toBe(
      "English, Nov 18 – Dec 1 vs Spanish, Nov 18 – Dec 1",
    );
  });
});

describe("recentMarkers", () => {
  it("keeps the 10 newest from the last 30 days, latest first", () => {
    const now = Date.parse("2026-12-07T00:00:00Z");
    const at = (days) => new Date(now - days * DAY_MS).toISOString();
    const markers = [
      // Timed after now: not offered yet.
      marker("next", "v-next", at(-0.01)),
      ...Array.from({ length: 12 }, (_, i) =>
        marker(`m${i}`, `v${i}`, at(i + 1)),
      ),
      marker("old", "v-old", at(31)),
    ].reverse();
    const kept = recentMarkers(markers, now);
    expect(kept.map((m) => m.id)).toEqual(
      Array.from({ length: 10 }, (_, i) => `m${i}`),
    );
  });
});
