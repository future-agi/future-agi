import React from "react";
import PropTypes from "prop-types";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import configsFixture from "src/sections/projects/Insights/__tests__/fixtures/configs.json";
import runFixture from "src/sections/projects/Insights/__tests__/fixtures/run_sessions_failures_v2.json";

const state = vi.hoisted(() => ({
  query: null,
  rows: [],
  denied: new Set(),
  canWrite: true,
  explorer: null,
  closeLoop: null,
  fixPlan: null,
  project: undefined,
  // The `enabled` argument of each project-detail read.
  projectReads: [],
  // Use the real cached read (needs a QueryClientProvider).
  realProjectRead: false,
}));
vi.mock("src/sections/projects/runPermission", async (original) => ({
  ...(await original()),
  useCanStartRuns: () => state.canWrite,
}));
vi.mock("../topicsApi", () => ({
  useTopicSources: () => ({ sources: {} }),
  useTopicsOverview: () => state.query,
}));
vi.mock("src/api/project/project-detail", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useGetProjectDetails: (id, enabled = true, ...rest) => {
      state.projectReads.push(enabled);
      if (state.realProjectRead) {
        return actual.useGetProjectDetails(id, enabled, ...rest);
      }
      return {
        data: state.project,
        error: null,
        isError: false,
        refetch: () => {},
      };
    },
  };
});
// For the Topics workspace (TopicsWorkspace) around the page.
vi.mock("src/api/errorFeed/error-feed", () => ({
  useObserveProjectList: () => ({
    data: [{ value: "p1", label: "Support bot" }],
    isLoading: false,
    isError: false,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-1" }),
}));
vi.mock(
  "src/sections/projects/Insights/insightsApi",
  async (importOriginal) => ({
    ...(await importOriginal()),
    collectRunUnits: vi.fn(async () => state.rows),
  }),
);
vi.mock(
  "src/sections/projects/LLMTracing/InstantEval/page/askPopulation",
  () => ({ MAX_HANDOVER: 2 }),
);
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({ allowed: true }),
  useFeatureDenied: (feature) => state.denied.has(feature),
}));
vi.mock("src/sections/projects/Insights/CategoryExplorer", () => {
  const Explorer = (props) => {
    state.explorer = props;
    return <div>{`explorer ${props.categoryId}`}</div>;
  };
  Explorer.propTypes = { categoryId: PropTypes.string };
  return { default: Explorer };
});
vi.mock("src/sections/projects/Insights/ExamplePanel", () => ({
  default: () => null,
}));
// The fix plan card has its own suite (topic/__tests__/CloseLoop.test.jsx).
vi.mock("../topic/CloseLoop", () => {
  const Card = (props) => {
    state.closeLoop = props;
    return (
      <section id="close-the-loop" tabIndex={-1}>
        fix plan card
      </section>
    );
  };
  return { default: Card, CLOSE_LOOP_ID: "close-the-loop" };
});
// The working steps have theirs (topic/__tests__/TopicFixPlan.test.jsx).
vi.mock("../topic/TopicFixPlan", () => ({
  default: (props) => {
    state.fixPlan = props;
    return (
      <section id="close-the-loop" tabIndex={-1}>
        fix plan steps
      </section>
    );
  },
}));
vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => <div>loading</div>,
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));

import { projectDetailQueryKey } from "src/api/project/project-detail";
import { collectRunUnits } from "src/sections/projects/Insights/insightsApi";
import axios, { endpoints } from "src/utils/axios";
import { readHandoff } from "src/sections/projects/observeHandoff";
import { Events, trackEvent } from "src/utils/Mixpanel";
import InsightsHubPage from "src/sections/insights-hub/InsightsHubPage";
import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setTopicsExploreOverride } from "../../topicsExploreFlag";
import { setTopicsLiveOverride } from "../../topicsLiveFlag";
import { setWhyExplainerOverride } from "../../why/whyExplainerFlag";
import { setTopicsCloseLoopOverride } from "../closeLoopFlag";
import TopicPage from "../TopicPage";
import { sampleOf, sampleText } from "../topicsFromInsights";

const run = runFixture.result;
const config = configsFixture.result.configs.find(
  (c) => c.id === run.config_id,
);
const theme = createTheme({ palette: palette("light"), typography });
const TOPIC = "a55e9078defc";
const NAME = "Unverified Claims and Fabricated Facts";
// A level-2 topic (a sub of TOPIC).
const SUB = "e6baf6f113b5";
// The date is local time (formatDay), so it comes from the same helper.
const LABEL = sampleText(sampleOf(config, run));
// The finished run as the report list names it, before its own read.
const LISTED = config.latest_run;
const LISTED_LABEL = sampleText(sampleOf(config, LISTED));
const UNAVAILABLE = "From report · sample unavailable";
const NO_SAMPLE = "From report · no sample yet";

function LocationProbe() {
  const { pathname, search } = useLocation();
  return <output data-testid="location">{`${pathname}${search}`}</output>;
}

const renderAt = (topicId = TOPIC, lens = "short", search = "", client) => {
  const page = (
    <ThemeProvider theme={theme}>
      <MemoryRouter
        initialEntries={[
          `/dashboard/insights/p1/topics/${lens}/${topicId}${search}`,
        ]}
      >
        <Routes>
          <Route
            path="/dashboard/insights/:observeId/topics/:lens/:topicId"
            element={<TopicPage />}
          />
          <Route path="*" element={<div>left the topic</div>} />
        </Routes>
        <LocationProbe />
      </MemoryRouter>
    </ThemeProvider>
  );
  return render(
    client ? (
      <QueryClientProvider client={client}>{page}</QueryClientProvider>
    ) : (
      page
    ),
  );
};

const landed = () =>
  new URL(screen.getByTestId("location").textContent, "http://x");

const LENS_PATH = "/dashboard/insights/p1/topics?lens=short";
const crumbs = () =>
  Array.from(
    document.querySelectorAll(".MuiBreadcrumbs-li"),
    (li) => li.textContent,
  );

beforeEach(() => {
  setTopicsLiveOverride(false);
  setTopicsExploreOverride(false);
  setWhyExplainerOverride(false);
  state.query = {
    source: { config, run },
    run,
    isLoading: false,
    isError: false,
    listOk: true,
    refetch: vi.fn(),
  };
  state.rows = ["u1", "u2", "u3"].map((id) => ({ unit_id: id, time: "t" }));
  state.denied = new Set();
  state.canWrite = true;
  state.explorer = null;
  state.closeLoop = null;
  state.fixPlan = null;
  state.project = { id: "p1", name: "Support bot", source: "observe" };
  state.projectReads = [];
  state.realProjectRead = false;
  vi.mocked(trackEvent).mockClear();
  vi.mocked(collectRunUnits).mockClear();
  vi.mocked(collectRunUnits).mockImplementation(async () => state.rows);
});

afterEach(() => {
  cleanup();
  setTopicsLiveOverride(null);
  setTopicsExploreOverride(null);
  setWhyExplainerOverride(null);
  setTopicsCloseLoopOverride(null);
  setTopicsTabOverride(null);
  delete Element.prototype.scrollIntoView;
});

describe("TopicPage", () => {
  it("shows the topic in its lens, labelled as a sample", () => {
    renderAt();
    expect(
      screen.getByRole("link", { name: "Where AI falls short" }),
    ).toHaveAttribute("href", "/dashboard/insights/p1/topics?lens=short");
    expect(screen.getByText(NAME)).toBeInTheDocument();
    expect(screen.getByText(`explorer ${TOPIC}`)).toBeInTheDocument();
    expect(LABEL).toMatch(/^From report · sample of 108 · as of /);
    expect(screen.getByRole("link", { name: LABEL })).toBeInTheDocument();
  });

  it("roots the breadcrumb at Topics, on the topic's lens", () => {
    renderAt();
    expect(crumbs()).toEqual(["Topics", "Where AI falls short", NAME]);
    expect(screen.getByRole("link", { name: "Topics" })).toHaveAttribute(
      "href",
      LENS_PATH,
    );
    expect(screen.getByText(NAME)).toHaveAttribute("aria-current", "page");
  });

  it("gives the sampled count and share in the title tooltip, label still shown", () => {
    renderAt();
    // 30 of the 108 sampled sessions.
    expect(screen.getByText(NAME)).toHaveAttribute(
      "title",
      `30 sessions · 28% of the sample · ${LABEL}`,
    );
    expect(screen.getByRole("link", { name: LABEL })).toBeVisible();
  });

  it("opens the title tooltip on keyboard focus", async () => {
    const user = userEvent.setup();
    renderAt();
    const title = screen.getByText(NAME);
    expect(screen.queryByRole("tooltip")).toBeNull();
    // Topics, the lens, then the title.
    await user.tab();
    await user.tab();
    await user.tab();
    expect(title).toHaveFocus();
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      `30 sessions · 28% of the sample · ${LABEL}`,
    );
    expect(title).toHaveAttribute("aria-describedby", tooltip.id);
  });

  it("mounts the category view without its own back button and actions", () => {
    renderAt();
    expect(state.explorer).toMatchObject({ categoryId: TOPIC, embedded: true });
  });

  it("sends topics_topic_opened when the page opens", () => {
    renderAt();
    expect(trackEvent).toHaveBeenCalledWith(Events.topicsTopicOpened, {
      project_id: "p1",
      lens: "short",
    });
  });

  it("checks the topic's sessions in Observe Ask with a yes/no question", async () => {
    renderAt();
    fireEvent.click(
      screen.getByRole("button", { name: "Check every session" }),
    );
    await waitFor(() =>
      expect(landed().pathname).toBe("/dashboard/insights/p1/ask"),
    );
    expect(collectRunUnits).toHaveBeenCalledWith(
      run.id,
      { category_id: TOPIC },
      expect.anything(),
    );
    const seed = readHandoff(landed().searchParams.get("seed"));
    expect(seed).toMatchObject({
      unit: "sessions",
      source: "Topics",
      label: `Topic is ${NAME} · 2 sessions`,
      // No root cause in this report: the question names the topic.
      questions: [
        { question: `Is this session about “${NAME}”?`, answerType: "yes_no" },
      ],
    });
    // The topic's sampled sessions, capped, not the report's whole scope.
    expect(seed.population.map((row) => row.id)).toEqual(["u1", "u2"]);
    expect(seed).not.toHaveProperty("filters");
    // Observe Ask says where it came from and leads back to the topic.
    expect(seed.back).toEqual({
      label: "Back to topic",
      href: `/dashboard/insights/p1/topics/short/${TOPIC}`,
      from: `From topic: ${NAME}`,
    });
    expect(trackEvent).toHaveBeenCalledWith(Events.topicsBridgeClicked, {
      project_id: "p1",
      lens: "short",
      to: "ask",
    });
  });

  it("writes the Check question from the topic's root cause", async () => {
    const cause = "The agent cites a policy the knowledge base does not have.";
    const withCause = {
      ...run,
      result: {
        ...run.result,
        categories: run.result.categories.map((c) =>
          c.id === TOPIC ? { ...c, insight: { root_cause: cause } } : c,
        ),
      },
    };
    state.query = {
      ...state.query,
      source: { config, run: withCause },
      run: withCause,
    };
    renderAt();
    fireEvent.click(
      screen.getByRole("button", { name: "Check every session" }),
    );
    await waitFor(() =>
      expect(landed().pathname).toBe("/dashboard/insights/p1/ask"),
    );
    expect(readHandoff(landed().searchParams.get("seed")).questions).toEqual([
      {
        question: `Does this session show the cause found for “${NAME}”? ${cause}`,
        answerType: "yes_no",
      },
    ]);
  });

  it("marks Check every session when Instant eval is denied", () => {
    state.denied = new Set(["instant_eval"]);
    renderAt();
    const button = screen.getByRole("button", {
      name: /^Check every session/,
    });
    expect(
      screen.getByRole("img", { name: "Enterprise feature" }),
    ).toBeInTheDocument();
    expect(button).toContainElement(
      screen.getByRole("img", { name: "Enterprise feature" }),
    );
  });

  it("opens a new report in Observe Insights over the topic's sessions, capped", async () => {
    renderAt();
    fireEvent.click(screen.getByRole("button", { name: "New report" }));
    await waitFor(() =>
      expect(landed().pathname).toBe("/dashboard/insights/p1/reports"),
    );
    expect(collectRunUnits).toHaveBeenCalledWith(
      run.id,
      { category_id: TOPIC },
      expect.anything(),
    );
    const seed = readHandoff(landed().searchParams.get("seed"));
    expect(seed.population.map((row) => row.id)).toEqual(["u1", "u2"]);
    expect(seed).toMatchObject({ source: `Topics: ${NAME}`, unit: "sessions" });
    expect(seed.back).toEqual({
      label: "Back to topic",
      href: `/dashboard/insights/p1/topics/short/${TOPIC}`,
      from: `From Topics: Where AI falls short · ${NAME}`,
    });
    expect(trackEvent).toHaveBeenCalledWith(Events.topicsBridgeClicked, {
      project_id: "p1",
      lens: "short",
      to: "reports",
    });
  });

  it("collects a level-2 topic's sessions by its sub-category", async () => {
    renderAt(SUB);
    fireEvent.click(screen.getByRole("button", { name: "New report" }));
    await waitFor(() =>
      expect(landed().pathname).toBe("/dashboard/insights/p1/reports"),
    );
    expect(collectRunUnits).toHaveBeenCalledWith(
      run.id,
      { sub_category_id: SUB },
      expect.anything(),
    );
  });

  it("shows a failed collect as a dismissable error and stays", async () => {
    vi.mocked(collectRunUnits).mockImplementation(async () => {
      throw new Error("down");
    });
    renderAt();
    fireEvent.click(screen.getByRole("button", { name: "New report" }));
    await screen.findByRole("alert");
    expect(landed().pathname).toBe(
      `/dashboard/insights/p1/topics/short/${TOPIC}`,
    );
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("names the project when the topic is not in it, still labelled", () => {
    renderAt("gone");
    expect(crumbs()).toEqual(["Topics", "Not found"]);
    expect(
      screen.getByText("This topic is not in Support bot"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("It may belong to another project, or it was removed."),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: LABEL })).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Back to Topics" }),
    ).toHaveAttribute("href", LENS_PATH);
    // The name comes from the frame's cached project, with no read of its own.
    expect(state.projectReads.length).toBeGreaterThan(0);
    expect(state.projectReads).not.toContain(true);
  });

  it("names the project from a stale cached read, with no request", () => {
    state.realProjectRead = true;
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    // Older than the read's staleTime, so an enabled read would refetch it.
    client.setQueryData(
      projectDetailQueryKey("p1"),
      { data: { result: { id: "p1", name: "Cached bot", source: "observe" } } },
      { updatedAt: Date.now() - 2 * 60 * 1000 },
    );
    const get = vi.spyOn(axios, "get").mockResolvedValue({ data: {} });
    try {
      renderAt("gone", "short", "", client);
      expect(
        screen.getByText("This topic is not in Cached bot"),
      ).toBeInTheDocument();
      expect(client.isFetching()).toBe(0);
      expect(get.mock.calls.map(([url]) => url)).not.toContain(
        endpoints.project.projectExperimentDetail("p1"),
      );
    } finally {
      get.mockRestore();
    }
  });

  it("says this project while the project name is not cached", () => {
    state.project = undefined;
    renderAt("gone");
    expect(
      screen.getByText("This topic is not in this project"),
    ).toBeInTheDocument();
  });

  it("keeps the no-such-lens title, labelled, with a way back", () => {
    state.query = { ...state.query, source: null, run: null };
    renderAt(TOPIC, "nope");
    expect(crumbs()).toEqual(["Topics", "Not found"]);
    expect(screen.getByText("No such lens")).toBeInTheDocument();
    expect(screen.getByText("From report · no sample yet")).toBeInTheDocument();
    expect(
      screen.queryByText(
        "It may belong to another project, or it was removed.",
      ),
    ).toBeNull();
    expect(
      screen.getByRole("link", { name: "Back to Topics" }),
    ).toHaveAttribute("href", "/dashboard/insights/p1/topics");
  });

  it("says when the lens has no finished report, still labelled", () => {
    state.query = { ...state.query, source: null, run: null };
    renderAt();
    expect(crumbs()).toEqual(["Topics", "Not found"]);
    expect(
      screen.getByText("No finished report for this lens"),
    ).toBeInTheDocument();
    expect(screen.getByText("From report · no sample yet")).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Back to Topics" }),
    ).toHaveAttribute("href", LENS_PATH);
  });

  it("shows a loader and a skeleton label on a cold load", () => {
    state.query = {
      ...state.query,
      source: null,
      run: null,
      isLoading: true,
      listOk: false,
    };
    renderAt();
    expect(screen.getByText("loading")).toBeInTheDocument();
    expect(screen.queryByText(NAME)).toBeNull();
    expect(
      screen.getByRole("link", { name: "Where AI falls short" }),
    ).toBeInTheDocument();
    expect(document.querySelector(".MuiSkeleton-root")).not.toBeNull();
    expect(screen.queryByText(NO_SAMPLE)).toBeNull();
  });

  it("labels the listed run's sample while its own read loads", () => {
    state.query = {
      ...state.query,
      source: { config, run: LISTED },
      run: null,
      isLoading: true,
    };
    renderAt();
    expect(screen.getByText("loading")).toBeInTheDocument();
    const label = screen.getByRole("link", { name: LISTED_LABEL });
    expect(LISTED_LABEL).toMatch(/^From report · sample of 108 · as of /);
    expect(label.getAttribute("href")).toContain(LISTED.id);
    expect(document.querySelector(".MuiSkeleton-root")).toBeNull();
  });

  it("keeps the listed run's sample label when its own read fails", () => {
    state.query = {
      ...state.query,
      source: { config, run: LISTED },
      run: null,
      isError: true,
    };
    renderAt();
    expect(screen.getByText("Could not load topic")).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: LISTED_LABEL }).getAttribute("href"),
    ).toContain(LISTED.id);
    expect(screen.queryByText(NO_SAMPLE)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(state.query.refetch).toHaveBeenCalledTimes(1);
  });

  it("says the sample is unavailable, not missing, when the list fails", () => {
    state.query = {
      ...state.query,
      source: null,
      run: null,
      isError: true,
      listOk: false,
    };
    renderAt();
    expect(screen.getByText("Could not load topic")).toBeInTheDocument();
    expect(screen.getByText(UNAVAILABLE)).toBeInTheDocument();
    expect(screen.queryByText(NO_SAMPLE)).toBeNull();
  });

  it.each([
    [
      "loading",
      () => {
        screen.getByText("loading");
        expect(screen.queryByText(NAME)).toBeNull();
        screen.getByRole("link", { name: "Where AI falls short" });
        expect(document.querySelector(".MuiSkeleton-root")).not.toBeNull();
      },
    ],
    [
      "error",
      () => {
        screen.getByText("Could not load topic");
        screen.getByText(UNAVAILABLE);
      },
    ],
    [
      "empty",
      () => {
        screen.getByText("No finished report for this lens");
        screen.getByText("From report · no sample yet");
        screen.getByRole("link", { name: "Back to Topics" });
      },
    ],
  ])("previews the %s state under the Topics breadcrumb", (preview, check) => {
    renderAt(TOPIC, "short", `?state=${preview}`);
    expect(screen.getByRole("link", { name: "Topics" })).toHaveAttribute(
      "href",
      LENS_PATH,
    );
    check();
  });

  describe("fix plan", () => {
    const turnOn = () => {
      setTopicsTabOverride(true);
      setTopicsCloseLoopOverride(true);
    };

    it("offers a viewer no fix, report or evaluation actions", () => {
      turnOn();
      state.canWrite = false;
      renderAt();
      for (const name of ["Fix plan", "New report", "Check every session"])
        expect(screen.queryByRole("button", { name })).toBeNull();
      expect(screen.getByText(`explorer ${TOPIC}`)).toBeInTheDocument();
      // The numbers stay: the card without its steps.
      expect(screen.getByText("fix plan card")).toBeInTheDocument();
      expect(state.fixPlan).toBeNull();
    });

    it("shows no fix plan card or button with the flag off", () => {
      setTopicsTabOverride(true);
      setTopicsCloseLoopOverride(false);
      renderAt();
      expect(screen.queryByRole("button", { name: "Fix plan" })).toBeNull();
      expect(screen.queryByText("fix plan steps")).toBeNull();
      expect(state.closeLoop).toBeNull();
      expect(state.fixPlan).toBeNull();
    });

    it("needs the Topics flag as well as its own", () => {
      setTopicsCloseLoopOverride(true);
      setTopicsTabOverride(false);
      renderAt();
      expect(screen.queryByRole("button", { name: "Fix plan" })).toBeNull();
      expect(state.closeLoop).toBeNull();
      expect(state.fixPlan).toBeNull();
    });

    // Without the explore views it offered one step and three marked "Soon",
    // although all four work.
    it("puts the working steps under the header, on the topic's report", async () => {
      turnOn();
      renderAt();
      const card = await screen.findByText("fix plan steps");
      expect(state.closeLoop).toBeNull();
      expect(state.fixPlan).toMatchObject({
        projectId: "p1",
        lens: "short",
        topic: expect.objectContaining({ id: TOPIC, name: NAME }),
        run,
        sample: sampleOf(config, run),
        askDenied: false,
        onEval: expect.any(Function),
      });
      // Between the header and the topic's categories.
      const explorer = screen.getByText(`explorer ${TOPIC}`);
      expect(
        card.compareDocumentPosition(explorer) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
    });

    it("passes on a denied Instant eval, so its steps are left out", async () => {
      turnOn();
      state.denied = new Set(["instant_eval"]);
      renderAt();
      await screen.findByText("fix plan steps");
      expect(state.fixPlan.askDenied).toBe(true);
    });

    it("scrolls to the card from the header's Fix plan button", async () => {
      turnOn();
      const scroll = vi.fn();
      Element.prototype.scrollIntoView = scroll;
      renderAt();
      await screen.findByText("fix plan steps");
      fireEvent.click(screen.getByRole("button", { name: "Fix plan" }));
      expect(scroll).toHaveBeenCalledTimes(1);
      expect(scroll.mock.contexts[0]).toBe(
        document.getElementById("close-the-loop"),
      );
      expect(document.activeElement).toBe(
        document.getElementById("close-the-loop"),
      );
    });

    it("keeps the card off a topic that isn't found", () => {
      turnOn();
      renderAt("gone");
      expect(screen.queryByRole("button", { name: "Fix plan" })).toBeNull();
      expect(state.closeLoop).toBeNull();
      expect(state.fixPlan).toBeNull();
    });
  });
});

// As routes/sections/dashboard.jsx nests it: the Topics workspace checks the
// project and tab, then the topic page answers its own ?state= preview.
describe("TopicPage inside the Topics workspace", () => {
  beforeEach(() => {
    setTopicsTabOverride(true);
  });

  afterEach(() => {
    // Unmount first, so no mounted flag listener updates state outside act().
    cleanup();
    setTopicsExploreOverride(null);
    setWhyExplainerOverride(null);
    setTopicsTabOverride(null);
  });

  const renderInWorkspace = (search) =>
    render(
      <HelmetProvider>
        <ThemeProvider theme={theme}>
          <MemoryRouter
            initialEntries={[
              `/dashboard/insights/p1/topics/short/${TOPIC}${search}`,
            ]}
          >
            <Routes>
              <Route
                path="/dashboard/insights/:observeId"
                element={<InsightsHubPage />}
              >
                <Route path="topics/:lens/:topicId" element={<TopicPage />} />
              </Route>
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </HelmetProvider>,
    );

  it("keeps project navigation in Topics when a deep link opens a topic", () => {
    setTopicsExploreOverride(true);
    setWhyExplainerOverride(false);
    renderInWorkspace("?state=loading");
    expect(screen.getByRole("combobox", { name: "Project" })).toHaveValue(
      "Support bot",
    );
    const nav = screen.getByRole("navigation", { name: "Insights tabs" });
    expect(nav).toHaveTextContent("Topics");
    expect(nav).toHaveTextContent("Ask");
    expect(nav).toHaveTextContent("Insights");
    expect(nav).not.toHaveTextContent("Overview");
    expect(nav).not.toHaveTextContent("Map");
  });

  it("previews the loading state on the topic page, under its breadcrumb", () => {
    renderInWorkspace("?state=loading");
    expect(crumbs()).toEqual(["Topics", "Where AI falls short"]);
    expect(
      screen.getByRole("link", { name: "Where AI falls short" }),
    ).toHaveAttribute("href", LENS_PATH);
    expect(screen.queryByText(NAME)).toBeNull();
    expect(document.querySelector(".MuiSkeleton-root")).not.toBeNull();
  });

  it("previews the error state on the topic page, under its breadcrumb", () => {
    renderInWorkspace("?state=error");
    expect(crumbs()).toEqual(["Topics", "Where AI falls short"]);
    expect(screen.getByText("Could not load topic")).toBeInTheDocument();
    expect(screen.getByText(UNAVAILABLE)).toBeInTheDocument();
    expect(screen.queryByText("Could not load this project")).toBeNull();
  });
});
