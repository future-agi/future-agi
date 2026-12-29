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
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useParams,
} from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { palette } from "src/theme/palette";
import { TracerDashboardMetricsResponse } from "src/generated/api-contracts/api.zod";

// The app's own axios, interceptors and all; the app-wide upgrade toast it
// raises on a licence refusal is watched here.
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
// The project's recent Ask questions, as the Ask group lists them; the
// read itself is the Ask history's, tested with it.
const askState = vi.hoisted(() => ({ runs: [] }));
vi.mock("../askMeasures", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useAskMeasures: () => ({
      measures: actual.askMeasures(askState.runs),
      isLoading: false,
    }),
  };
});

import { AxiosError } from "axios";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import axios from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { enqueueSnackbar as upgradeToast } from "notistack";
import { MEASURE_MENU_TITLE, MEASURE_REFUSALS } from "../MeasureMenu";
import ScopeMenus from "../ScopeMenus";
import { countWords, measureRequest } from "../whyApi";
import {
  RELEASE_COMPARE,
  SCOPE_FILTERS,
  comparedExplanation,
  explanation,
  scopedExplanation,
} from "./whyFixtures";

const theme = createTheme({ palette: palette("light") });
const PROJECT_ID = "p1";
// A start sent through the real POST is checked against the API contract,
// which takes a project by its UUID.
const UUID_PROJECT_ID = "3b6f0c2a-0000-4000-8000-000000000010";
const START_PATH = "/tracer/why/explanations/";

// Per-eval rows as the catalog writes them for one eval config.
const evalRow = (id, displayName, outputType) => ({
  name: id,
  property_id: `eval_config:${id}`,
  property_kind: "eval_config",
  display_name: displayName,
  category: "eval_metric",
  source: "all",
  sources: ["all"],
  output_type: outputType,
});

const EVAL_ROWS = [
  evalRow(
    "7d9f3c1e-0000-4000-8000-000000000001",
    "Task completion",
    "PASS_FAIL",
  ),
  evalRow("5b2e0a41-0000-4000-8000-000000000002", "Tone", "SCORE"),
  evalRow("1c4d6e8f-0000-4000-8000-000000000003", "Topic", "CHOICES"),
];

// The page the menu reads, passed through the catalog's response contract:
// it drops any field the contract does not name, so a renamed field empties
// the Evals group here as it would in the app.
const CATALOG_PAGE = TracerDashboardMetricsResponse.parse({
  status: true,
  result: { metrics: EVAL_ROWS, has_more: false },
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

function menuTree({ client, role, projectId, saved, entry = "/here" }) {
  return (
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ authenticated: true, role }}>
          <MemoryRouter initialEntries={[entry]}>
            <Routes>
              <Route
                path="/here"
                element={
                  <ScopeMenus explanation={saved} projectId={projectId} />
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

// `moveTo` shows the menu for another explanation, as the page does when
// the user opens one.
function renderMenu({
  role = "Member",
  saved = explanation(),
  projectId = PROJECT_ID,
  entry = "/here",
} = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  const view = render(menuTree({ client, role, projectId, saved, entry }));
  const moveTo = (projectId, next) =>
    view.rerender(menuTree({ client, role, projectId, saved: next, entry }));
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

async function settle(answer) {
  await act(async () => {
    answer();
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

const trigger = () => screen.getByTestId("why-scope-measure");
const openMenu = async () => {
  fireEvent.click(trigger());
  return screen.findByRole("menu", { name: MEASURE_MENU_TITLE });
};

// A catalog page as the server sends it, through the same contract.
const catalogPage = (rows, hasMore) =>
  TracerDashboardMetricsResponse.parse({
    status: true,
    result: { metrics: rows, has_more: hasMore },
  });

// The bodies the server refuses a start with. A licence refusal carries
// `upgrade_required`, which the app's upgrade toast answers.
const REFUSAL_BODIES = {
  402: {
    status: false,
    error: { message: "Insights is not in this plan" },
    upgrade_required: true,
  },
  429: { status: false, code: "rate_limited", message: "Too many requests" },
};

// The transport under the app's axios: each request it is sent waits until
// the test answers it, so the interceptors see a real answer or refusal.
const realAdapter = axios.defaults.adapter;
function heldTransport() {
  const held = { requests: [] };
  axios.defaults.adapter = (config) =>
    new Promise((resolve, reject) => {
      held.requests.push(config);
      held.answer = (data) =>
        resolve({ data, status: 200, statusText: "OK", headers: {}, config });
      held.refuse = (status) =>
        reject(
          new AxiosError(
            `Request failed with status code ${status}`,
            AxiosError.ERR_BAD_REQUEST,
            config,
            null,
            {
              data: REFUSAL_BODIES[status],
              status,
              statusText: "",
              headers: {},
              config,
            },
          ),
        );
    });
  return held;
}

// Starts go through the real POST and its interceptors from here on.
function realPost() {
  vi.mocked(axios.post).mockRestore();
  return heldTransport();
}

// The real POST's contract check would otherwise load the contract on the
// first start and hold it back.
beforeAll(() => loadOpenApiContract());

beforeEach(() => {
  vi.spyOn(axios, "get").mockResolvedValue({ data: CATALOG_PAGE });
  vi.spyOn(axios, "post").mockResolvedValue({
    data: { result: { id: "e2", status: "pending" } },
  });
  vi.mocked(enqueueSnackbar).mockClear();
  vi.mocked(upgradeToast).mockClear();
  askState.runs = [];
});

afterEach(() => {
  vi.restoreAllMocks();
  axios.defaults.adapter = realAdapter;
});

describe("Measure", () => {
  it("shows the measure being explained and names what it does", async () => {
    renderMenu();
    // Labelled, as the toolbar's other controls are.
    expect(trigger()).toHaveTextContent(/^Measure Task completion$/);
    expect(trigger()).toHaveAccessibleName("Measure Task completion");
    expect(trigger()).toBeEnabled();
    expect(countWords(MEASURE_MENU_TITLE)).toBeLessThanOrEqual(4);
    fireEvent.mouseOver(trigger());
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      MEASURE_MENU_TITLE,
    );
  });

  it("lists the system metrics and the project's evals, read only once opened", async () => {
    renderMenu();
    expect(axios.get).not.toHaveBeenCalled();
    const menu = await openMenu();
    for (const name of [
      "Error rate",
      "Latency (typical)",
      "Latency (slowest 1 in 20)",
      "Cost",
      "Span count",
    ]) {
      expect(within(menu).getByRole("menuitem", { name })).toBeInTheDocument();
    }
    expect(
      await within(menu).findByRole("menuitem", { name: "Tone" }),
    ).toBeInTheDocument();
    expect(axios.get).toHaveBeenCalledWith("/tracer/dashboard/metrics/", {
      params: expect.objectContaining({
        project_ids: "p1",
        per_eval_config: true,
        category: "eval_metric",
      }),
      signal: expect.anything(),
      timeout: expect.any(Number),
    });
    // An eval that returns choices has no single value to explain.
    expect(within(menu).queryByRole("menuitem", { name: "Topic" })).toBeNull();
    // The measure being explained is the selected one.
    expect(
      within(menu).getByRole("menuitem", { name: "Task completion" }),
    ).toHaveClass("Mui-selected");
    expect(document.body).not.toHaveTextContent(/\bp(50|95)\b/);
  });

  it("filters the numbers by what is typed in its search box, which has the focus", async () => {
    renderMenu();
    const menu = await openMenu();
    await within(menu).findByRole("menuitem", { name: "Tone" });
    const search = within(menu).getByRole("textbox", {
      name: "Search numbers...",
    });
    expect(search).toHaveFocus();
    fireEvent.change(search, { target: { value: "latency SLOWEST" } });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Latency (slowest 1 in 20)", "No evals match"]);
    // A letter typed in the box stays there: the menu does not jump to an
    // item that starts with it.
    fireEvent.keyDown(search, { key: "t" });
    expect(search).toHaveFocus();
    fireEvent.change(search, { target: { value: "tone" } });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["No measures match", "Tone"]);
    // The arrow key moves from the box to the items.
    fireEvent.keyDown(search, { key: "ArrowDown" });
    expect(within(menu).getByRole("menuitem", { name: "Tone" })).toHaveFocus();
  });

  it("starts the same windows' explanation for the picked measure and opens it", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e2", status: "pending" } },
    });
    renderMenu();
    const menu = await openMenu();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Error rate" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledWith(
      START_PATH,
      {
        project_id: "p1",
        metric: { type: "system_metric", id: "error_rate" },
        start: "2026-11-18T00:00:00+00:00",
        end: "2026-12-02T00:00:00+00:00",
        bucket: "hour",
      },
      // Measure says a licence refusal itself.
      { upgradeRefusalHandled: true },
    );
    expect(await screen.findByText("opened e2")).toBeInTheDocument();
  });

  it("lists the project's recent Ask questions and explains one's answer over the same days", async () => {
    askState.runs = [
      {
        taskId: "t1",
        items: [
          {
            configId: "c1",
            question: "Did the agent resolve it?",
            labels: ["Yes", "No"],
          },
        ],
      },
    ];
    renderMenu();
    const menu = await openMenu();
    expect(within(menu).getByText("Ask questions")).toBeInTheDocument();
    fireEvent.click(
      within(menu).getByRole("menuitem", {
        name: "“Did the agent resolve it?” · No",
      }),
    );
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(vi.mocked(axios.post).mock.calls[0][1]).toEqual({
      project_id: "p1",
      metric: {
        type: "ask_answer",
        task_id: "t1",
        config_id: "c1",
        label: "No",
      },
      start: "2026-11-18T00:00:00+00:00",
      end: "2026-12-02T00:00:00+00:00",
      bucket: "hour",
    });
  });

  it("keeps the way back on the page it opens, and names the number picked", async () => {
    const origin = {
      from: "topics",
      filters: [{ key: "attr:language", op: "eq", value: "Spanish" }],
    };
    renderMenu({ entry: { pathname: "/here", state: origin } });
    const menu = await openMenu();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Error rate" }));
    expect(await screen.findByText("opened e2")).toBeInTheDocument();
    const opened = screen.getByTestId("opened-state").textContent;
    expect(JSON.parse(opened)).toEqual({
      ...origin,
      subject: { topic: false, name: "Error rate", lens: null },
    });
  });

  it("offers the next page of evals, and picks an eval found only there", async () => {
    const choices = [
      evalRow("1c4d6e8f-0000-4000-8000-000000000003", "Topic", "CHOICES"),
    ];
    const score = [
      evalRow("5b2e0a41-0000-4000-8000-000000000002", "Tone", "SCORE"),
    ];
    vi.mocked(axios.get)
      .mockResolvedValueOnce({ data: catalogPage(choices, true) })
      .mockResolvedValueOnce({ data: catalogPage(score, false) });
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e3", status: "pending" } },
    });
    renderMenu();
    const menu = await openMenu();
    const more = await within(menu).findByRole("menuitem", {
      name: "Load more evals",
    });
    // More may follow, so an all-choices page says nothing is missing yet.
    expect(within(menu).queryByText(/^No evals/)).toBeNull();
    expect(axios.get).toHaveBeenCalledTimes(1);
    fireEvent.click(more);
    const tone = await within(menu).findByRole("menuitem", { name: "Tone" });
    // One page per ask, and the last page offers no more.
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(vi.mocked(axios.get).mock.calls[1][1].params.page).toBe(2);
    expect(
      within(menu).queryByRole("menuitem", { name: "Load more evals" }),
    ).toBeNull();
    fireEvent.click(tone);
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(vi.mocked(axios.post).mock.calls[0][1].metric).toEqual({
      type: "eval_metric",
      id: "5b2e0a41-0000-4000-8000-000000000002",
    });
  });

  it("says no eval can be explained only after the last page, apart from a project with none", async () => {
    const choices = [
      evalRow("1c4d6e8f-0000-4000-8000-000000000003", "Topic", "CHOICES"),
    ];
    vi.mocked(axios.get)
      .mockResolvedValueOnce({ data: catalogPage(choices, true) })
      .mockResolvedValueOnce({ data: catalogPage(choices, false) });
    const view = renderMenu();
    const menu = await openMenu();
    fireEvent.click(
      await within(menu).findByRole("menuitem", { name: "Load more evals" }),
    );
    expect(
      await within(menu).findByText("No evals with one value to explain"),
    ).toBeInTheDocument();
    expect(within(menu).queryByText("No evals in this project")).toBeNull();
    view.unmount();

    vi.mocked(axios.get).mockResolvedValue({ data: catalogPage([], false) });
    renderMenu();
    expect(
      await within(await openMenu()).findByText("No evals in this project"),
    ).toBeInTheDocument();
  });

  it("keeps the evals already read when a later page fails, and reads that page again", async () => {
    const first = [
      evalRow("5b2e0a41-0000-4000-8000-000000000002", "Tone", "SCORE"),
    ];
    const second = [
      evalRow("9e8d7c6b-0000-4000-8000-000000000004", "Grounded", "SCORE"),
    ];
    vi.mocked(axios.get)
      .mockResolvedValueOnce({ data: catalogPage(first, true) })
      .mockRejectedValueOnce({ statusCode: 503 })
      .mockRejectedValueOnce({ statusCode: 503 })
      .mockRejectedValueOnce({ statusCode: 503 })
      .mockResolvedValueOnce({ data: catalogPage(second, false) });
    renderMenu();
    const menu = await openMenu();
    fireEvent.click(
      await within(menu).findByRole("menuitem", { name: "Load more evals" }),
    );
    const retry = await within(menu).findByRole("menuitem", {
      name: "Couldn't load more evals. Try again",
    });
    // Page one stays pickable, and nothing says the evals could not load.
    expect(
      within(menu).getByRole("menuitem", { name: "Tone" }),
    ).not.toHaveAttribute("aria-disabled", "true");
    expect(within(menu).queryByText("Couldn't load evals")).toBeNull();
    // The same open menu reads page two again.
    fireEvent.click(retry);
    expect(
      await within(menu).findByRole("menuitem", { name: "Grounded" }),
    ).toBeInTheDocument();
    expect(vi.mocked(axios.get).mock.calls.at(-1)[1].params.page).toBe(2);
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Tone" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(vi.mocked(axios.post).mock.calls[0][1].metric.id).toBe(
      "5b2e0a41-0000-4000-8000-000000000002",
    );
  });

  it("hides the evals already read once a later page is refused", async () => {
    const first = [
      evalRow("5b2e0a41-0000-4000-8000-000000000002", "Tone", "SCORE"),
    ];
    vi.mocked(axios.get)
      .mockResolvedValueOnce({ data: catalogPage(first, true) })
      .mockRejectedValueOnce({ statusCode: 403 });
    renderMenu();
    const menu = await openMenu();
    fireEvent.click(
      await within(menu).findByRole("menuitem", { name: "Load more evals" }),
    );
    expect(
      await within(menu).findByText("Couldn't load evals"),
    ).toBeInTheDocument();
    expect(within(menu).queryByRole("menuitem", { name: "Tone" })).toBeNull();
    // A refusal is not retried, and no page is offered again.
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(
      within(menu).queryByRole("menuitem", { name: /more evals/ }),
    ).toBeNull();
  });

  it("asks an eval by its configured id", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e3", status: "pending" } },
    });
    renderMenu();
    const menu = await openMenu();
    fireEvent.click(
      await within(menu).findByRole("menuitem", { name: "Tone" }),
    );
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(vi.mocked(axios.post).mock.calls[0][1].metric).toEqual({
      type: "eval_metric",
      id: "5b2e0a41-0000-4000-8000-000000000002",
    });
    expect(await screen.findByText("opened e3")).toBeInTheDocument();
  });

  it("keeps a comparison around a release on the same release", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e4", status: "pending" } },
    });
    renderMenu({ saved: comparedExplanation() });
    const menu = await openMenu();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Cost" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledWith(
      START_PATH,
      {
        project_id: "p1",
        metric: { type: "system_metric", id: "cost" },
        start: RELEASE_COMPARE.before.start,
        end: RELEASE_COMPARE.before.end,
        bucket: "hour",
        compare: "before_marker",
        marker_id: "m1",
      },
      { upgradeRefusalHandled: true },
    );
  });

  it("leaves an Ask answer's step out when asking about another measure", async () => {
    const base = explanation();
    const saved = explanation({
      request: {
        ...base.request,
        metric: {
          type: "ask_answer",
          task_id: "t1",
          config_id: "c1",
          label: "No",
        },
        label: "“No” answers",
        split_at: "2026-11-25T00:00:00.000Z",
      },
    });
    renderMenu({ saved });
    const menu = await openMenu();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Error rate" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    // The server takes split_at for an Ask answer only.
    expect(axios.post).toHaveBeenCalledWith(
      START_PATH,
      {
        project_id: "p1",
        metric: { type: "system_metric", id: "error_rate" },
        start: "2026-11-18T00:00:00+00:00",
        end: "2026-12-02T00:00:00+00:00",
        bucket: "hour",
      },
      { upgradeRefusalHandled: true },
    );
  });

  it.each([
    [
      "keeps its filters for a system metric",
      "Cost",
      { type: "system_metric", id: "cost" },
      { scope: { filters: SCOPE_FILTERS } },
    ],
    [
      "asks an eval about the whole project",
      "Tone",
      { type: "eval_metric", id: "5b2e0a41-0000-4000-8000-000000000002" },
      {},
    ],
  ])("from a filtered explanation, %s", async (_label, name, metric, scope) => {
    renderMenu({ saved: scopedExplanation() });
    const menu = await openMenu();
    fireEvent.click(await within(menu).findByRole("menuitem", { name }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    // The server reads filters for system metrics only.
    expect(axios.post).toHaveBeenCalledWith(
      START_PATH,
      {
        project_id: "p1",
        metric,
        start: "2026-11-18T00:00:00+00:00",
        end: "2026-12-02T00:00:00+00:00",
        bucket: "hour",
        ...scope,
      },
      { upgradeRefusalHandled: true },
    );
  });

  it("starts nothing when the measure already explained is picked", async () => {
    renderMenu();
    const menu = await openMenu();
    fireEvent.click(
      await within(menu).findByRole("menuitem", { name: "Task completion" }),
    );
    await settle(() => {});
    expect(axios.post).not.toHaveBeenCalled();
  });

  it.each([402, 429])(
    "says a %s refusal next to the control, not in a toast",
    async (code) => {
      // The refusal comes back through the app's own interceptors.
      const said = MEASURE_REFUSALS[code];
      const saved = explanation({ project_id: UUID_PROJECT_ID });
      const transport = realPost();
      renderMenu({ projectId: UUID_PROJECT_ID, saved });
      const menu = await openMenu();
      fireEvent.click(
        within(menu).getByRole("menuitem", { name: "Error rate" }),
      );
      await waitFor(() => expect(transport.requests).toHaveLength(1));
      expect(transport.requests[0].url).toBe(START_PATH);
      await settle(() => transport.refuse(code));
      expect(await screen.findByRole("alert")).toHaveTextContent(said);
      expect(screen.getAllByRole("alert")).toHaveLength(1);
      // Neither Measure's toast nor the app's upgrade toast says it again.
      expect(upgradeToast).not.toHaveBeenCalled();
      expect(enqueueSnackbar).not.toHaveBeenCalled();
      // Another start, without the opt-out, keeps the app's upgrade toast.
      if (code === 402) {
        const body = measureRequest(saved, {
          type: "system_metric",
          id: "error_rate",
        });
        const other = axios.post(START_PATH, body).catch(() => null);
        await waitFor(() => expect(transport.requests).toHaveLength(2));
        await settle(() => transport.refuse(402));
        await other;
        expect(upgradeToast).toHaveBeenCalledTimes(1);
      }
      expect(screen.queryByText(/^opened/)).toBeNull();
      expect(trigger()).toBeEnabled();
      expect(countWords(said)).toBeLessThanOrEqual(10);
    },
  );

  it("reports any other failure in a toast", async () => {
    vi.mocked(axios.post).mockRejectedValue(new Error("Network Error"));
    renderMenu();
    const menu = await openMenu();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Error rate" }));
    // The start was sent; the toast is for its failure.
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("still lists the system metrics when the evals can't be read", async () => {
    vi.mocked(axios.get).mockRejectedValue({ statusCode: 404 });
    renderMenu();
    const menu = await openMenu();
    expect(
      await within(menu).findByText("Couldn't load evals"),
    ).toBeInTheDocument();
    expect(
      within(menu).getByRole("menuitem", { name: "Error rate" }),
    ).toBeInTheDocument();
  });

  it("is not offered to a viewer, who can't start an explanation", () => {
    renderMenu({ role: "Viewer" });
    expect(trigger()).toBeDisabled();
  });

  it("turns Compare off while a start from Measure is answering", async () => {
    const post = heldPost();
    renderMenu();
    const compare = () => screen.getByRole("button", { name: /^Compare / });
    expect(compare()).toBeEnabled();
    const menu = await openMenu();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Error rate" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(trigger()).toBeDisabled();
    // Compare cannot start a second explanation that would race to open.
    expect(compare()).toBeDisabled();
    fireEvent.click(compare());
    expect(screen.queryByRole("menu")).toBeNull();
    await settle(() =>
      post.resolve({ data: { result: { id: "e2", status: "pending" } } }),
    );
    expect(axios.post).toHaveBeenCalledTimes(1);
    expect(await screen.findByText("opened e2")).toBeInTheDocument();
  });

  it.each([
    ["answers", (transport) => transport.answer({ result: { id: "e2" } })],
    ["is refused", (transport) => transport.refuse(402)],
  ])(
    "neither opens nor reports a start that %s after the user moved on",
    async (_label, deliver) => {
      const transport = realPost();
      const { moveTo } = renderMenu({
        projectId: UUID_PROJECT_ID,
        saved: explanation({ project_id: UUID_PROJECT_ID }),
      });
      const menu = await openMenu();
      fireEvent.click(
        within(menu).getByRole("menuitem", { name: "Error rate" }),
      );
      await waitFor(() => expect(transport.requests).toHaveLength(1));
      // The same project, another explanation, while the start is still out.
      moveTo(
        UUID_PROJECT_ID,
        explanation({ id: "e9", project_id: UUID_PROJECT_ID }),
      );
      expect(trigger()).toBeEnabled();
      await settle(() => deliver(transport));
      expect(screen.queryByText(/^opened/)).toBeNull();
      expect(screen.queryByRole("alert")).toBeNull();
      expect(enqueueSnackbar).not.toHaveBeenCalled();
      expect(upgradeToast).not.toHaveBeenCalled();
    },
  );
});
