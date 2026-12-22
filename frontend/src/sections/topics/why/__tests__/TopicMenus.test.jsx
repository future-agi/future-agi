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
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

// Topics' reads answer from here; each records what it was asked.
const state = vi.hoisted(() => ({
  reads: [],
  answers: {},
  config: { data: undefined, isLoading: false },
}));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/sections/topics/explore/live/liveApi", () => ({
  readLiveTopics: vi.fn(),
  useLiveRead: (kind, params, enabled) => {
    state.reads.push({ kind, params, enabled });
    return state.answers[kind] ?? { isPending: true };
  },
}));
vi.mock(
  "src/sections/topics/explore/api/configApi",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useTopicsConfig: () => state.config,
  }),
);

import { addIcon } from "@iconify/react";
import axios from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import bundledIcons from "src/components/iconify/offline-icons.json";
import { MEASURE_MENU_TITLE, MEASURE_REFUSALS } from "../MeasureMenu";
import ScopeMenus from "../ScopeMenus";
import { SCOPE_MENU_TITLE } from "../TopicScopeMenu";
import { COMPARE_NEEDS_NO_FILTERS, COMPARE_REPORT_DAYS } from "../whyTopics";
import { explanation } from "./whyFixtures";

// The menus' chevron, from the bundled set, so it draws on the first
// render: an icon not yet loaded draws nothing.
addIcon(
  "solar:alt-arrow-down-linear",
  bundledIcons["solar:alt-arrow-down-linear"],
);

const theme = createTheme({ palette: palette("light") });
const START_PATH = "/tracer/why/explanations/";
const TOPIC_ID = "11111111-0000-4000-8000-000000000001";
const OTHER_TOPIC = "22222222-0000-4000-8000-000000000002";
const FILTERS = [{ key: "attr:language", op: "eq", value: "Spanish" }];

const loaded = (data) => ({
  data,
  isPending: false,
  isSuccess: true,
  isError: false,
});

// The lens's catalog as Topics serves it, in a run project's words.
const CATALOG = {
  default: "resolution_rate",
  caption: "Explain another number",
  groups: [
    {
      // As the server names it; the menu heads it "Measures".
      id: "builtin",
      label: "Built in",
      items: [
        { id: "resolution_rate", label: "Task completed" },
        { id: "escalation_rate", label: "Return rate" },
        { id: "sentiment_avg", label: "Sentiment" },
        { id: "signal_reasked", label: "Re-asked" },
        { id: "thumbs_down_rate", label: "Thumbs-down rate" },
      ],
    },
    {
      id: "evals",
      label: "Evals",
      items: [{ id: "eval:c1", label: "Eval · Tone" }],
    },
    {
      id: "attributes",
      label: "Attributes",
      items: [{ id: "attr:plan_tier", label: "Plan tier" }],
    },
  ],
};

const OVERVIEW = {
  topics: [
    { id: TOPIC_ID, name: "Refund status", sessions: 1240 },
    { id: OTHER_TOPIC, name: "Order tracking", sessions: 310 },
  ],
};

// A live topic's resolution rate, as Topics saves it.
function topicExplanation({ metric = {}, scope = {} } = {}) {
  const base = explanation();
  const asked = {
    type: "topic_measure",
    id: "resolution_rate",
    topic_id: TOPIC_ID,
    lens: "want",
    name: "Refund status",
    measure_label: "Task completed",
    ...metric,
  };
  return explanation({
    metric: asked,
    label: "Refund status · Task completed",
    request: {
      ...base.request,
      metric: asked,
      label: "Refund status · Task completed",
      window: { ...base.request.window, bucket: "day" },
      scope: {
        topic_id: asked.topic_id,
        lens: "want",
        name: asked.name,
        ...scope,
      },
    },
  });
}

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

function renderMenus({ saved = topicExplanation(), role = "Member" } = {}) {
  const client = new QueryClient();
  return render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ authenticated: true, role }}>
          <MemoryRouter
            initialEntries={[
              {
                pathname: "/here",
                state: { from: "weekly-changes", filters: FILTERS },
              },
            ]}
          >
            <Routes>
              <Route
                path="/here"
                element={
                  <ScopeMenus
                    explanation={saved}
                    projectId="p1"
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
    </ThemeProvider>,
  );
}

const measureButton = () => screen.getByTestId("why-scope-measure");
const scopeButton = () => screen.getByTestId("why-scope-scope");
const compareButton = () => screen.getByTestId("why-scope-compare");
const openedState = async () =>
  JSON.parse((await screen.findByTestId("opened-state")).textContent);

beforeEach(() => {
  state.reads = [];
  state.answers = { measures: loaded(CATALOG), overview: loaded(OVERVIEW) };
  state.config = {
    data: { status: "live", lenses: [{ id: "want", name: "What users want" }] },
    isLoading: false,
  };
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.post).mockReset();
  vi.mocked(axios.post).mockResolvedValue({
    data: { result: { id: "e2", status: "pending" } },
  });
  vi.mocked(enqueueSnackbar).mockClear();
});

describe("A topic's toolbar", () => {
  it("names the measure by itself, the topic as its scope, and what it compares", () => {
    renderMenus();
    expect(measureButton()).toHaveTextContent(/^Measure Task completed$/);
    expect(scopeButton()).toHaveTextContent(/^Scope Refund status$/);
    expect(compareButton()).toHaveTextContent(
      /^Compare When it started: Nov 25$/,
    );
    for (const control of [measureButton(), scopeButton(), compareButton()]) {
      expect(control.tagName).toBe("BUTTON");
      expect(control).toHaveAttribute("aria-haspopup", "menu");
      expect(control.querySelector("svg")).not.toBeNull();
    }
    // Only the Scope's topics are read before a menu opens, so its list is
    // there at once; the measures wait for Measure.
    expect(new Set(state.reads.map((read) => read.kind))).toEqual(
      new Set(["overview"]),
    );
  });

  it("offers the lens's measures a topic can explain, grouped as Topics groups them", async () => {
    renderMenus();
    fireEvent.click(measureButton());
    const menu = await screen.findByRole("menu", { name: MEASURE_MENU_TITLE });
    expect(state.reads).toContainEqual({
      kind: "measures",
      params: { project_id: "p1", lens: "want" },
      enabled: true,
    });
    const names = within(menu)
      .getAllByRole("menuitem")
      .map((item) => item.textContent);
    expect(names).toEqual([
      "Task completed",
      "Return rate",
      "Sentiment",
      "Re-asked",
      "Eval · Tone",
    ]);
    expect(within(menu).getByText("Measures")).toBeInTheDocument();
    expect(within(menu).queryByText("Built in")).toBeNull();
    expect(within(menu).getByText("Evals")).toBeInTheDocument();
    expect(within(menu).queryByText("Thumbs-down rate")).toBeNull();
    expect(within(menu).queryByText("Plan tier")).toBeNull();
    expect(
      within(menu).getByRole("menuitem", { name: "Task completed" }),
    ).toHaveClass("Mui-selected");
  });

  it("says why there is no eval to pick when the lens has none", async () => {
    state.answers = {
      ...state.answers,
      measures: loaded({
        ...CATALOG,
        groups: CATALOG.groups.filter((group) => group.id !== "evals"),
      }),
    };
    renderMenus();
    fireEvent.click(measureButton());
    const menu = await screen.findByRole("menu", { name: MEASURE_MENU_TITLE });
    expect(within(menu).getByText("Evals")).toBeInTheDocument();
    expect(within(menu).getByTestId("why-measure-no-evals")).toHaveTextContent(
      "No evals score this topic yet",
    );
  });

  it("offers a report sample only the readings its report keeps", async () => {
    renderMenus({ saved: topicExplanation({ metric: { run_id: "r1" } }) });
    fireEvent.click(measureButton());
    const menu = await screen.findByRole("menu", { name: MEASURE_MENU_TITLE });
    const names = within(menu)
      .getAllByRole("menuitem")
      .map((item) => item.textContent);
    expect(names).toEqual(["Task completed", "Return rate", "Sentiment"]);
  });

  it("starts the picked measure for the same topic and days, and opens it", async () => {
    renderMenus();
    fireEvent.click(measureButton());
    const menu = await screen.findByRole("menu", { name: MEASURE_MENU_TITLE });
    fireEvent.click(
      within(menu).getByRole("menuitem", { name: "Return rate" }),
    );
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledWith(
      START_PATH,
      {
        project_id: "p1",
        metric: {
          type: "topic_measure",
          id: "escalation_rate",
          topic_id: TOPIC_ID,
          lens: "want",
        },
        start: "2026-11-18T00:00:00+00:00",
        end: "2026-12-02T00:00:00+00:00",
        bucket: "day",
      },
      { upgradeRefusalHandled: true },
    );
    expect(await screen.findByText("opened e2")).toBeInTheDocument();
    // The new page keeps this page's way back, and names its topic.
    expect(await openedState()).toEqual({
      from: "weekly-changes",
      filters: FILTERS,
      subject: { topic: true, name: "Refund status", lens: "want" },
    });
  });

  it("starts nothing when the measure already explained is picked", async () => {
    renderMenus();
    fireEvent.click(measureButton());
    const menu = await screen.findByRole("menu", { name: MEASURE_MENU_TITLE });
    fireEvent.click(
      within(menu).getByRole("menuitem", { name: "Task completed" }),
    );
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("copies a filtered topic's filters on the server, never sending them", async () => {
    renderMenus({ saved: topicExplanation({ scope: { filter_count: 1 } }) });
    fireEvent.click(measureButton());
    const menu = await screen.findByRole("menu", { name: MEASURE_MENU_TITLE });
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Sentiment" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [, body] = vi.mocked(axios.post).mock.calls[0];
    expect(body.filters_from).toBe("e1");
    expect(body).not.toHaveProperty("topic_filters");
    expect(body.metric.id).toBe("sentiment_avg");
  });

  it("lists the lens's topics under its name, read only once opened", async () => {
    renderMenus();
    fireEvent.click(scopeButton());
    const menu = await screen.findByRole("menu", { name: SCOPE_MENU_TITLE });
    expect(state.reads).toContainEqual({
      kind: "overview",
      params: {
        project_id: "p1",
        lens: "want",
        start: "2026-11-18T00:00:00+00:00",
        end: "2026-12-02T00:00:00+00:00",
        measure: "resolution_rate",
      },
      enabled: true,
    });
    expect(within(menu).getByText("What users want")).toBeInTheDocument();
    const rows = within(menu).getAllByRole("menuitem");
    // All topics first, counting every topic's sessions, as the design has
    // it; then the lens's topics.
    expect(rows.map((row) => row.textContent)).toEqual([
      "All topics1,550",
      "Refund status1,240",
      "Order tracking310",
    ]);
    expect(rows[0]).not.toHaveClass("Mui-selected");
    expect(rows[1]).toHaveClass("Mui-selected");
  });

  it("starts the same measure over every topic from All topics", async () => {
    renderMenus();
    fireEvent.click(scopeButton());
    const menu = await screen.findByRole("menu", { name: SCOPE_MENU_TITLE });
    fireEvent.click(within(menu).getByTestId("why-scope-all-topics"));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [, body] = vi.mocked(axios.post).mock.calls[0];
    // A lens and no topic: the server reads every session.
    expect(body.metric).toEqual({
      type: "topic_measure",
      id: "resolution_rate",
      lens: "want",
    });
    expect((await openedState()).subject).toEqual({
      topic: true,
      name: "All topics",
      lens: "want",
    });
  });

  it("names All topics as the scope of an explanation over every topic", async () => {
    const every = topicExplanation({
      metric: { topic_id: undefined, name: "All topics" },
    });
    renderMenus({ saved: every });
    expect(scopeButton()).toHaveTextContent(/^Scope All topics$/);
    fireEvent.click(scopeButton());
    const menu = await screen.findByRole("menu", { name: SCOPE_MENU_TITLE });
    expect(within(menu).getByTestId("why-scope-all-topics")).toHaveClass(
      "Mui-selected",
    );
    // Picking it again starts nothing; a topic explains that topic.
    fireEvent.click(within(menu).getByTestId("why-scope-all-topics"));
    expect(axios.post).not.toHaveBeenCalled();
    fireEvent.click(scopeButton());
    const again = await screen.findByRole("menu", { name: SCOPE_MENU_TITLE });
    fireEvent.click(within(again).getByText("Order tracking"));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(vi.mocked(axios.post).mock.calls[0][1].metric).toEqual({
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: OTHER_TOPIC,
      lens: "want",
    });
  });

  it("reads the lens's topics as the page opens, so the menu lists them at once", async () => {
    renderMenus();
    // Before the menu is opened, the read has already started.
    expect(state.reads).toContainEqual(
      expect.objectContaining({
        kind: "overview",
        params: expect.objectContaining({ lens: "want" }),
        enabled: true,
      }),
    );
    fireEvent.click(scopeButton());
    const menu = await screen.findByRole("menu", { name: SCOPE_MENU_TITLE });
    expect(within(menu).queryByText("Loading topics")).toBeNull();
    expect(within(menu).getByTestId("why-scope-all-topics")).toHaveTextContent(
      "All topics1,550",
    );
  });

  it("filters the lens's topics by what is typed in its search box", async () => {
    renderMenus();
    fireEvent.click(scopeButton());
    const menu = await screen.findByRole("menu", { name: SCOPE_MENU_TITLE });
    const search = within(menu).getByRole("textbox", {
      name: "Search topics...",
    });
    expect(search).toHaveFocus();
    fireEvent.change(search, { target: { value: "order" } });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((row) => row.textContent),
    ).toEqual(["Order tracking310"]);
    fireEvent.change(search, { target: { value: "billing" } });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((row) => row.textContent),
    ).toEqual(["No topics match"]);
  });

  it("filters the lens's measures by what is typed in its search box", async () => {
    renderMenus();
    fireEvent.click(measureButton());
    const menu = await screen.findByRole("menu", { name: MEASURE_MENU_TITLE });
    const search = within(menu).getByRole("textbox", {
      name: "Search numbers...",
    });
    fireEvent.change(search, { target: { value: "re" } });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Return rate", "Re-asked"]);
  });

  it("reads a report sample's topics from its run", async () => {
    renderMenus({ saved: topicExplanation({ metric: { run_id: "r1" } }) });
    fireEvent.click(scopeButton());
    const menu = await screen.findByRole("menu", { name: SCOPE_MENU_TITLE });
    // Every topic is read live, so a sample offers its own topics only.
    expect(within(menu).queryByTestId("why-scope-all-topics")).toBeNull();
    expect(state.reads).toContainEqual({
      kind: "overview",
      params: {
        project_id: "p1",
        lens: "want",
        source: "insights_report",
        run_id: "r1",
      },
      enabled: true,
    });
  });

  it("starts the same measure for another topic, named while it loads", async () => {
    renderMenus();
    fireEvent.click(scopeButton());
    const menu = await screen.findByRole("menu", { name: SCOPE_MENU_TITLE });
    fireEvent.click(within(menu).getByText("Order tracking"));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [, body] = vi.mocked(axios.post).mock.calls[0];
    expect(body.metric).toEqual({
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: OTHER_TOPIC,
      lens: "want",
    });
    expect((await openedState()).subject).toEqual({
      topic: true,
      name: "Order tracking",
      lens: "want",
    });
  });

  it.each([402, 429])(
    "says a %s refusal next to the control, not in a toast",
    async (code) => {
      vi.mocked(axios.post).mockRejectedValue({ statusCode: code });
      renderMenus();
      fireEvent.click(measureButton());
      const menu = await screen.findByRole("menu", {
        name: MEASURE_MENU_TITLE,
      });
      fireEvent.click(
        within(menu).getByRole("menuitem", { name: "Return rate" }),
      );
      expect(await screen.findByRole("alert")).toHaveTextContent(
        MEASURE_REFUSALS[code],
      );
      expect(enqueueSnackbar).not.toHaveBeenCalled();
      expect(screen.queryByText(/^opened/)).toBeNull();
      expect(measureButton()).toBeEnabled();
    },
  );

  it("starts one at a time across the three menus", async () => {
    let answer;
    vi.mocked(axios.post).mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    renderMenus();
    fireEvent.click(scopeButton());
    const menu = await screen.findByRole("menu", { name: SCOPE_MENU_TITLE });
    fireEvent.click(within(menu).getByText("Order tracking"));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    for (const control of [measureButton(), scopeButton(), compareButton()]) {
      expect(control).toBeDisabled();
    }
    fireEvent.click(measureButton());
    expect(screen.queryByRole("menu")).toBeNull();
    await act(async () => {
      answer({ data: { result: { id: "e2", status: "pending" } } });
    });
    expect(axios.post).toHaveBeenCalledTimes(1);
    expect(await screen.findByText("opened e2")).toBeInTheDocument();
  });

  it("is off for a Viewer, who can't start an explanation", () => {
    renderMenus({ role: "Viewer" });
    expect(measureButton()).toBeDisabled();
    expect(scopeButton()).toBeDisabled();
    expect(compareButton()).toBeDisabled();
  });

  it.each([
    [
      "a filtered topic",
      { scope: { filter_count: 2 } },
      COMPARE_NEEDS_NO_FILTERS,
    ],
    ["a report sample", { metric: { run_id: "r1" } }, COMPARE_REPORT_DAYS],
  ])(
    "keeps Compare off for %s, and says why",
    async (_label, options, reason) => {
      renderMenus({ saved: topicExplanation(options) });
      expect(compareButton()).toBeDisabled();
      expect(measureButton()).toBeEnabled();
      fireEvent.mouseOver(compareButton().parentElement);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(reason);
    },
  );
});

// Topics' settings read as Topics answers it while Topics is off for the
// organization: its lens reads and its topic starts would answer the same.
const TOPICS_OFF = {
  data: undefined,
  error: { statusCode: 404 },
  isError: true,
  isLoading: false,
};
const controls = () => [measureButton(), scopeButton(), compareButton()];

describe("A topic's toolbar while Topics is off", () => {
  it.each([
    ["a report sample", { metric: { run_id: "r1" } }, "Topic · report sample"],
    ["a live topic", {}, "Live topic"],
  ])(
    "shows %s's measure, topic and days as set values",
    async (_label, options, scopeTip) => {
      state.config = TOPICS_OFF;
      renderMenus({ saved: topicExplanation(options) });
      expect(measureButton()).toHaveTextContent(/^Measure Task completed$/);
      expect(scopeButton()).toHaveTextContent(/^Scope Refund status$/);
      expect(compareButton()).toHaveTextContent(
        /^Compare When it started: Nov 25$/,
      );
      for (const control of controls()) {
        expect(control.tagName).not.toBe("BUTTON");
        expect(control).not.toHaveAttribute("aria-haspopup");
        fireEvent.click(control);
      }
      // No menu opens, so nothing is read from Topics or started.
      expect(screen.queryByRole("menu")).toBeNull();
      expect(state.reads).toEqual([]);
      expect(axios.post).not.toHaveBeenCalled();
      fireEvent.mouseOver(scopeButton());
      expect(await screen.findByRole("tooltip")).toHaveTextContent(scopeTip);
    },
  );

  it("keeps a report sample's menus while Topics answers", async () => {
    renderMenus({ saved: topicExplanation({ metric: { run_id: "r1" } }) });
    expect(measureButton()).toBeEnabled();
    expect(scopeButton()).toHaveAttribute("aria-haspopup", "menu");
    fireEvent.click(scopeButton());
    expect(
      await screen.findByRole("menu", { name: SCOPE_MENU_TITLE }),
    ).toBeInTheDocument();
  });

  it("keeps the menus when the settings read failed without a refusal", () => {
    state.config = { ...TOPICS_OFF, error: { statusCode: 500 } };
    renderMenus();
    for (const control of controls()) {
      expect(control.tagName).toBe("BUTTON");
      expect(control).toHaveAttribute("aria-haspopup", "menu");
    }
  });
});
