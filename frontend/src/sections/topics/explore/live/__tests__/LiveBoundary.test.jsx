import React from "react";
import { beforeEach, describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import LiveBoundary from "../LiveBoundary";
import TopicRowMenu from "../../TopicRowMenu";
import { readLiveTopics } from "../liveApi";

const state = vi.hoisted(() => ({
  reports: [],
  canWrite: true,
  config: null,
  get: vi.fn(),
  put: vi.fn(),
  post: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: state.get, put: state.put, post: state.post },
}));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => state.canWrite,
}));
vi.mock("src/sections/projects/Insights/insightsApi", () => ({
  useInsightsConfigs: () => ({ data: state.reports, isSuccess: true }),
}));
vi.mock("../../topicsApi", () => ({
  useTopicSources: () => ({ sources: {} }),
}));
vi.mock("../../../why/whyList", () => ({ useWhyInTopics: () => ({ on: true }) }));
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  useTraceFilterProperties: () => ({ data: [] }),
  PropertyPicker: () => null,
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const theme = createTheme({ palette: palette("light"), typography });
const ok = (result) => Promise.resolve({ data: { status: true, result } });
const setup = (entry = "/") => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, retryDelay: 0 } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[entry]}>
          <LiveBoundary projectId="one">
            <div>Saved report data</div>
          </LiveBoundary>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
};
beforeEach(() => {
  state.reports = [];
  state.canWrite = true;
  state.config = {
    project_id: "one",
    status: "off",
    reading_mode: "basic",
    coverage_rate: 1,
    readiness_s: 600,
  };
  state.get.mockReset().mockImplementation((url) =>
    url.endsWith("/pricing/")
      ? ok({
          billed: true,
          per_1k: { topics: { fast: 4 } },
          cap: { used: 12 },
        })
      : ok(state.config),
  );
  state.post
    .mockReset()
    .mockResolvedValue({ data: { result: { status: "backfilling" } } });
  state.put
    .mockReset()
    .mockImplementation((url, body) => ok({ ...state.config, ...body }));
});
describe("Topics first visit", () => {
  it("requires an explicit switch if live processing was disabled after filtering", async () => {
    state.reports = [{ unit: "sessions", lens: "usage" }];
    setup("/?cohort=expired");
    expect(await screen.findByText(/Live selection unavailable/)).toBeVisible();
    expect(screen.queryByText("Saved report data")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Open saved reports" }));
    expect(await screen.findByText("Saved report data")).toBeVisible();
  });
  it("does not start a workflow when opening settings, then confirms Basic before enabling", async () => {
    setup();
    fireEvent.click(
      await screen.findByRole("button", { name: "Set up live Topics" }),
    );
    expect(screen.getByRole("radio", { name: "Basic" })).toBeChecked();
    expect(state.post).not.toHaveBeenCalled();
    expect(state.put).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("Quiet time (minutes)"), {
      target: { value: "1" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Turn on Topics" }));
    await waitFor(() =>
      expect(state.post).toHaveBeenCalledWith("/tracer/topics/setup/enable/", {
        project_id: "one",
        confirm: true,
      }),
    );
    expect(state.put).toHaveBeenCalledWith(
      "/tracer/topics/config/",
      expect.objectContaining({
        reading_mode: "basic",
        coverage_rate: 1,
        readiness_s: 60,
      }),
    );
  });
  it("preserves an existing report and requires an explicit assisted model choice", async () => {
    state.reports = [{ unit: "sessions", lens: "usage" }];
    setup();
    expect(await screen.findByText("Saved report data")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Set up live Topics" }));
    fireEvent.click(screen.getByRole("radio", { name: "AI-assisted" }));
    expect(await screen.findByText(/4 credits \/ 1,000/)).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Preview sample" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Turn on Topics" }),
    ).toBeDisabled();
    expect(state.post).not.toHaveBeenCalled();
  });
  it("does not enable when the backend ignores the requested mode", async () => {
    state.put.mockImplementation(() =>
      ok({ ...state.config, reading_mode: "model" }),
    );
    setup();
    fireEvent.click(
      await screen.findByRole("button", { name: "Set up live Topics" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Turn on Topics" }));
    expect(
      await screen.findByText(/Reading mode was not confirmed/),
    ).toBeVisible();
    expect(state.post).not.toHaveBeenCalled();
  });
  it("leaves disabled deployments on saved reports", async () => {
    state.get.mockRejectedValue({ statusCode: 404 });
    setup();
    expect(await screen.findByText("Saved report data")).toBeVisible();
    expect(screen.queryByText("Set up live Topics")).toBeNull();
  });
  it("keeps a viewer out of setup and shows no fabricated sample", async () => {
    state.canWrite = false;
    setup();
    expect(await screen.findByText(/Ask an admin/)).toBeVisible();
    expect(screen.queryByText("Run report")).toBeNull();
    expect(screen.queryByText("Set up live Topics")).toBeNull();
    expect(state.post).not.toHaveBeenCalled();
  });
  it("serializes filters once and routes Explore and Split through generated contracts", async () => {
    const filters = [{ column_id: "provider" }];
    const signal = new AbortController().signal;
    await readLiveTopics(
      "explore",
      { project_id: "one", view: "spend", filters },
      signal,
    );
    expect(state.get).toHaveBeenCalledWith("/tracer/topics/explore/spend/", {
      params: { project_id: "one", filters: JSON.stringify(filters) },
      signal,
    });
    await readLiveTopics("split", { project_id: "one", filters }, signal);
    expect(state.post).toHaveBeenCalledWith(
      "/tracer/topics/split/",
      { project_id: "one", filters },
      { signal },
    );
  });
});

describe("Live Topics workspace", () => {
  it("does not offer a viewer an action menu whose target is write-only", () => {
    state.canWrite = false;
    render(
      <TopicRowMenu
        live
        topic={{ id: "r1", name: "Refunds", sessions: 1 }}
        onOpen={vi.fn()}
        onCheck={vi.fn()}
        onExplain={vi.fn()}
      />,
    );
    expect(screen.queryByRole("button")).toBeNull();
  });
  it("keeps report data out of a live project and fetches expensive views only on selection", async () => {
    const measure = {
      id: "error_share",
      unit: "pct",
      label: "Hit an error",
      higher_is_better: false,
    };
    const row = {
      id: "refunds",
      lens: "want",
      name: "Refunds",
      sessions: 508,
      users: 11,
      measure: { value: 0.2, previous: 0.1, delta: 0.1 },
      outcomes: { resolved: 0, unclear: 508 },
      sparkline: [
        { date: "2026-11-01", value: 45 },
        { date: "2026-11-02", value: 47 },
      ],
    };
    state.config = {
      ...state.config,
      status: "live",
      enabled: true,
      lenses: [
        { id: "want", name: "What users want" },
        { id: "did", map_only: true },
      ],
      coverage: { sessions_sorted: 508, sessions_total: 1200 },
    };
    state.get.mockImplementation((path) => {
      if (path.endsWith("/measures/"))
        return ok({
          groups: [
            {
              items: [
                { id: "resolution_rate", label: "Resolution rate" },
                measure,
              ],
            },
          ],
        });
      if (path.endsWith("/overview/"))
        return ok({ topics: [row], measure, totals: { sessions: 508 } });
      if (path.endsWith("/changes/")) return ok({ cards: [] });
      if (path.endsWith("/config/")) return ok(state.config);
      throw new Error("Unexpected eager request " + path);
    });
    setup();
    expect(
      await screen.findByRole(
        "button",
        { name: "View: Session bars" },
        { timeout: 8000 },
      ),
    ).toBeVisible();
    expect(
      await screen.findByRole("button", { name: "Measure: Hit an error" }),
    ).toBeVisible();
    expect(
      await screen.findByRole("heading", { name: "Refunds" }),
    ).toBeVisible();
    expect(
      screen.getByRole("link", { name: /^Refunds/ }).getAttribute("href"),
    ).toContain("source=live");
    expect(screen.queryByText("Saved report data")).toBeNull();
    expect(screen.queryByText("Resolved")).toBeNull();
    // Basic error counts are already on the overview. No second, costly
    // change-analysis read is needed to select the most affected subject.
    expect(
      state.get.mock.calls.some(([url]) => url.endsWith("/changes/")),
    ).toBe(false);
    expect(new Set(state.get.mock.calls.map(([url]) => url))).toEqual(
      new Set([
        "/tracer/topics/config/",
        "/tracer/topics/overview/",
        "/tracer/topics/measures/",
      ]),
    );
    expect(state.post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Saved reports" }));
    expect(await screen.findByText("Saved report data")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "View live Topics" }),
    ).toBeVisible();
  });
});

it("waits for the initial sort before mounting any live result requests", async () => {
  state.config = {
    ...state.config,
    status: "backfilling",
    enabled: true,
    lenses: [{ id: "want", name: "What users want" }],
    backfill: { done: 8, total: 50 },
  };
  setup();
  expect(await screen.findByText("Finding your first topics")).toBeVisible();
  expect(
    screen.getByRole("progressbar", { name: "Sorting progress" }),
  ).toHaveAttribute("aria-valuenow", "16");
  expect(screen.queryByText("Could not read live topics")).toBeNull();
  expect(state.get.mock.calls.every(([url]) => url.endsWith("/config/"))).toBe(
    true,
  );
});
