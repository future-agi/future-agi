import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

// Which page a topic's address opens: the live topic page whenever Topics
// is live for the project, the report's only when the link asks for it.

const h = vi.hoisted(() => ({
  live: true,
  config: { isLoading: false, isError: false, data: null },
  prefetch: vi.fn(),
}));

vi.mock("../../topicsLiveFlag", () => ({
  useTopicsLiveEnabled: () => h.live,
  isTopicsLiveEnabled: () => h.live,
}));
vi.mock("../api/configApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useTopicsConfig: () => h.config,
}));
vi.mock("../topic/LiveTopicDetail", () => ({
  default: () => <div>live topic page</div>,
}));
vi.mock("../api/topicApi", async (importOriginal) => ({
  ...(await importOriginal()),
  prefetchTopicDetail: (...args) => h.prefetch(...args),
}));
vi.mock("../topicsApi", () => ({
  useTopicSources: () => ({ sources: {} }),
  useTopicsOverview: () => ({
    isLoading: true,
    isError: false,
    listOk: false,
    source: null,
    run: null,
    refetch: () => {},
  }),
}));
vi.mock("src/api/project/project-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetProjectDetails: () => ({ data: { id: "p1", name: "Support bot" } }),
}));
vi.mock("src/sections/projects/runPermission", async (importOriginal) => ({
  ...(await importOriginal()),
  useCanStartRuns: () => true,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureDenied: () => false,
}));
vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => <div>report topic page</div>,
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));

import { isTopicsActive } from "../api/configApi";
import TopicPage from "../TopicPage";

const theme = createTheme({ palette: palette("light") });
const TOPIC = "0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e";

const open = (search = "") =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter
        initialEntries={[
          `/dashboard/insights/p1/topics/want/${TOPIC}${search}`,
        ]}
      >
        <Routes>
          <Route
            path="/dashboard/insights/:observeId/topics/:lens/:topicId"
            element={<TopicPage />}
          />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );

const settings = (status, projectId = "p1") => ({
  isLoading: false,
  isError: false,
  data: { project_id: projectId, status },
});

beforeEach(() => {
  h.live = true;
  h.config = settings("live");
  h.prefetch.mockReset();
});

describe("a topic's address", () => {
  for (const status of ["live", "backfilling", "paused_credits"]) {
    it(`opens the live topic page when Topics is ${status}`, async () => {
      h.config = settings(status);
      open();
      expect(await screen.findByText("live topic page")).toBeInTheDocument();
      expect(screen.queryByText("report topic page")).toBeNull();
    });
  }

  it("opens the report's topic page when Topics is off for the project", () => {
    h.config = settings("off");
    open();
    expect(screen.getByText("report topic page")).toBeInTheDocument();
  });

  it("opens the report's topic page when the settings can't be read", () => {
    h.config = { isLoading: false, isError: true, data: undefined };
    open();
    expect(screen.getByText("report topic page")).toBeInTheDocument();
  });

  it("never reads another project's settings as this one's", () => {
    h.config = settings("live", "p2");
    open();
    expect(screen.getByText("report topic page")).toBeInTheDocument();
  });

  for (const search of ["?source=report", "?run=r1", "?source=report&run=r1"]) {
    it(`opens the report's topic page when the link asks (${search})`, () => {
      open(search);
      expect(screen.getByText("report topic page")).toBeInTheDocument();
    });
  }

  it("waits for the settings before choosing", () => {
    h.config = { isLoading: true, isError: false, data: undefined };
    open();
    expect(screen.getByLabelText("Loading topic")).toBeInTheDocument();
    expect(screen.queryByText("report topic page")).toBeNull();
  });

  it("starts the topic's read while the settings still load", () => {
    h.config = { isLoading: true, isError: false, data: undefined };
    const start = "2026-12-12T00:00:00.000Z";
    const end = "2026-12-19T00:00:00.000Z";
    open(`?start=${start}&end=${end}&measure=resolution_rate`);
    expect(screen.getByLabelText("Loading topic")).toBeInTheDocument();
    expect(h.prefetch).toHaveBeenCalledWith(undefined, "p1", TOPIC, {
      start,
      end,
      measure: "resolution_rate",
      compare: "prev7",
    });
  });

  it("starts no read for a link without its whole scope, or with filters", () => {
    h.config = { isLoading: true, isError: false, data: undefined };
    open("?measure=resolution_rate");
    open("?start=a&end=b&measure=resolution_rate&cohort=c1");
    expect(h.prefetch).not.toHaveBeenCalled();
  });

  it("opens the live page for source=live without reading the settings", async () => {
    h.config = settings("off");
    open("?source=live");
    expect(await screen.findByText("live topic page")).toBeInTheDocument();
  });

  it("keeps the report's page with live Topics off in this app", () => {
    h.live = false;
    open();
    expect(screen.getByText("report topic page")).toBeInTheDocument();
  });
});

describe("isTopicsActive", () => {
  it("is true only for this project's live, sorting or paused Topics", () => {
    const live = { project_id: "p1", status: "live" };
    expect(isTopicsActive(live, "p1")).toBe(true);
    expect(isTopicsActive({ ...live, status: "previewing" }, "p1")).toBe(false);
    expect(isTopicsActive(live, "p2")).toBe(false);
    expect(isTopicsActive(null, "p1")).toBe(false);
  });
});
