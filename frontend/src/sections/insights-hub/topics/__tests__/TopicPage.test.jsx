import React from "react";
import PropTypes from "prop-types";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import configsFixture from "src/sections/projects/Insights/__tests__/fixtures/configs.json";
import runFixture from "src/sections/projects/Insights/__tests__/fixtures/run_sessions_failures_v2.json";

const state = vi.hoisted(() => ({
  query: null,
  rows: [],
  denied: new Set(),
  explorer: null,
}));
vi.mock("../topicsApi", () => ({
  useTopicSources: () => ({ sources: {} }),
  useTopicsOverview: () => state.query,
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
vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => <div>loading</div>,
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));

import { collectRunUnits } from "src/sections/projects/Insights/insightsApi";
import { readHandoff } from "src/sections/projects/observeHandoff";
import { Events, trackEvent } from "src/utils/Mixpanel";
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

function LocationProbe() {
  const { pathname, search } = useLocation();
  return <output data-testid="location">{`${pathname}${search}`}</output>;
}

const renderAt = (topicId = TOPIC, lens = "short", search = "") =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter
        initialEntries={[`/dashboard/insights/p1/topics/${lens}/${topicId}${search}`]}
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
    </ThemeProvider>,
  );

const landed = () =>
  new URL(screen.getByTestId("location").textContent, "http://x");

beforeEach(() => {
  state.query = {
    source: { config, run },
    run,
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  };
  state.rows = ["u1", "u2", "u3"].map((id) => ({ unit_id: id, time: "t" }));
  state.denied = new Set();
  state.explorer = null;
  vi.mocked(trackEvent).mockClear();
  vi.mocked(collectRunUnits).mockClear();
  vi.mocked(collectRunUnits).mockImplementation(async () => state.rows);
});

describe("TopicPage", () => {
  it("shows the topic in its lens, labelled as a sample", () => {
    renderAt();
    expect(
      screen.getByRole("link", { name: "Where it falls short" }),
    ).toHaveAttribute("href", "/dashboard/insights/p1/topics?lens=short");
    expect(screen.getByText(NAME)).toBeInTheDocument();
    expect(screen.getByText(`explorer ${TOPIC}`)).toBeInTheDocument();
    expect(LABEL).toMatch(/^From report · sample of 108 · as of /);
    expect(screen.getByRole("link", { name: LABEL })).toBeInTheDocument();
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

  it("checks every session in the hub's Ask with a yes/no question", () => {
    renderAt();
    fireEvent.click(
      screen.getByRole("button", { name: "Check every session" }),
    );
    const url = landed();
    expect(url.pathname).toBe("/dashboard/insights/p1/ask");
    expect(readHandoff(url.searchParams.get("seed"))).toMatchObject({
      unit: "sessions",
      source: "Topics",
      questions: [
        { question: `Is this session about “${NAME}”?`, answerType: "yes_no" },
      ],
    });
    expect(trackEvent).toHaveBeenCalledWith(Events.topicsBridgeClicked, {
      project_id: "p1",
      lens: "short",
      to: "ask",
    });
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

  it("opens a new report in the hub over the topic's sessions, capped", async () => {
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
    expect(landed().pathname).toBe(`/dashboard/insights/p1/topics/short/${TOPIC}`);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("says so when the topic is not in the latest report", () => {
    renderAt("gone");
    expect(
      screen.getByText("Topic not in the latest report"),
    ).toBeInTheDocument();
    expect(screen.getByText(/^From report · sample of 108/)).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Back to topics" }),
    ).toHaveAttribute("href", "/dashboard/insights/p1/topics?lens=short");
  });

  it("says when the lens has no finished report, still labelled", () => {
    state.query = { ...state.query, source: null, run: null };
    renderAt();
    expect(
      screen.getByText("No finished report for this lens"),
    ).toBeInTheDocument();
    expect(screen.getByText("From report · no sample yet")).toBeInTheDocument();
  });

  it("shows a loader while loading and a retry on error", () => {
    state.query = { ...state.query, isLoading: true };
    const { unmount } = renderAt();
    expect(screen.getByText("loading")).toBeInTheDocument();
    expect(screen.queryByText(NAME)).toBeNull();
    unmount();

    state.query = { ...state.query, isLoading: false, isError: true };
    renderAt();
    expect(screen.getByText("Could not load topic")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(state.query.refetch).toHaveBeenCalledTimes(1);
  });
});
