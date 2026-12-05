import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import configsFixture from "src/sections/projects/Insights/__tests__/fixtures/configs.json";

// Reports' ways into change explanations, mounted the way the hub and
// Observe mount them: the "Why did a number change?" template in the rail
// and in New report, and the rail's CHANGE EXPLANATIONS section.

const mocks = vi.hoisted(() => ({
  readQuery: vi.fn(),
  post: vi.fn(),
  actionCredits: vi.fn(),
  collect: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    post: (...args) =>
      args[1]?.action ? mocks.actionCredits(...args) : mocks.post(...args),
    patch: vi.fn(),
    delete: vi.fn(),
  },
  readQuery: (...args) => mocks.readQuery(...args),
  endpoints: {
    project: {
      insightsConfigs: () => "/tracer/insights/configs/",
      insightsConfig: (id) => `/tracer/insights/configs/${id}/`,
      insightsDraft: () => "/tracer/insights/draft/",
      insightsPreview: () => "/tracer/insights/preview/",
      insightsRuns: () => "/tracer/insights/runs/",
      insightsRun: (id) => `/tracer/insights/runs/${id}/`,
      insightsRunUnits: (id) => `/tracer/insights/runs/${id}/units/`,
      insightsRunAsk: (id) => `/tracer/insights/runs/${id}/ask/`,
      insightsRunStop: (id) => `/tracer/insights/runs/${id}/stop/`,
      insightsEstimate: () => "/tracer/insights/estimate/",
    },
  },
}));
// The list path reaches the generated contract with the backend change.
vi.mock("src/api/contracts/api-surface", async (importOriginal) => ({
  ...(await importOriginal()),
  apiPath: (template) => template,
}));
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  default: () => null,
}));
vi.mock("src/sections/projects/observePopulation", async (importOriginal) => ({
  ...(await importOriginal()),
  collectPopulation: (...args) => mocks.collect(...args),
}));

import axios from "src/utils/axios";
import InsightsView from "src/sections/projects/Insights/InsightsView";
import { InsightsHubContext } from "../../hubContext";
import { setInsightsHubOverride } from "../../insightsHubFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import { WhyTemplateOption } from "../WhyReportsEntry";

const PROJECT = "1b9823aa-866c-400e-b60e-d99ae498d72a";
const LIST_PATH = "/tracer/why/explanations/";
const ok = (result) => Promise.resolve({ data: { status: true, result } });

const SAVED = [
  {
    id: "e1",
    project_id: PROJECT,
    status: "completed",
    metric: { type: "system_metric", id: "error_rate" },
    label: "error rate",
    window: {
      start: "2026-11-18T00:00:00+00:00",
      end: "2026-12-02T00:00:00+00:00",
      bucket: "hour",
    },
    headline: "Prompt v2.4 · 30 of 31 points",
    family: "agent",
    confidence: "likely",
    truth_status: "still_true",
    recovered_at: null,
    snapshot_at: "2026-12-02T00:00:00+00:00",
  },
  {
    id: "e2",
    project_id: PROJECT,
    status: "running",
    metric: { type: "system_metric", id: "cost" },
    label: "cost",
    headline: null,
    family: null,
    confidence: null,
    truth_status: "unknown",
    recovered_at: null,
    snapshot_at: null,
  },
];

const whyReads = () =>
  vi.mocked(axios.get).mock.calls.filter(([url]) => url === LIST_PATH);

function renderReports({ inHub, search = "?new=1&lens=usage" }) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const theme = createTheme({ palette: palette("light"), typography });
  const view = <InsightsView />;
  const base = inHub
    ? `/dashboard/insights/${PROJECT}/reports`
    : `/dashboard/observe/${PROJECT}/insights`;
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[`${base}${search}`]}>
          <Routes>
            <Route
              path="/dashboard/insights/:observeId/reports"
              element={
                <InsightsHubContext.Provider
                  value={{ inHub: true, projectId: PROJECT, setProject() {} }}
                >
                  {view}
                </InsightsHubContext.Provider>
              }
            />
            <Route
              path="/dashboard/observe/:observeId/insights"
              element={view}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

function memoryStorage() {
  const items = new Map();
  return {
    getItem: (key) => (items.has(key) ? items.get(key) : null),
    setItem: (key, value) => items.set(key, String(value)),
    removeItem: (key) => items.delete(key),
    clear: () => items.clear(),
  };
}

beforeEach(() => {
  // 1440px wide: the rail starts open.
  window.matchMedia = vi.fn((query) => ({
    matches: 1440 >= Number(/min-width:\s*(\d+)px/.exec(query)?.[1] ?? 0),
    media: query,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
  vi.stubGlobal("localStorage", memoryStorage());
  setInsightsHubOverride(true);
  setWhyExplainerOverride(true);
  vi.mocked(axios.get).mockImplementation((url) =>
    url === LIST_PATH
      ? ok({ explanations: SAVED })
      : Promise.reject(new Error(`unexpected ${url}`)),
  );
  mocks.readQuery.mockImplementation((url) =>
    url === "/tracer/insights/configs/"
      ? ok(configsFixture.result)
      : Promise.reject(new Error(`unexpected ${url}`)),
  );
  mocks.actionCredits.mockImplementation(() => ok({ credits_estimate: null }));
  mocks.collect.mockImplementation(() =>
    Promise.resolve({
      items: [],
      total: 0,
      totalIsLowerBound: false,
      truncated: false,
    }),
  );
  mocks.post.mockImplementation(() =>
    ok({ population: 0, population_is_lower_bound: false, sample_size: 0 }),
  );
});

afterEach(() => {
  setInsightsHubOverride(null);
  setWhyExplainerOverride(null);
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("In the Insights hub, with the whyExplainer flag on", () => {
  it("offers the template in the rail and in New report, opening the list", async () => {
    renderReports({ inHub: true });
    await screen.findByRole("radiogroup", { name: "What to learn" });
    // The rail's templates show once its reports have loaded.
    await screen.findByText("Start from a template");
    const templates = screen.getAllByTestId("why-template");
    expect(templates).toHaveLength(2);
    templates.forEach((template) => {
      expect(template).toHaveTextContent("Why did a number change?");
      expect(template).toHaveAttribute(
        "href",
        `/dashboard/insights/${PROJECT}/reports/why`,
      );
    });
    // The template is not a lens: the lenses keep their own radios.
    const lenses = screen.getByRole("radiogroup", { name: "What to learn" });
    expect(within(lenses).queryByText("Why did a number change?")).toBeNull();
  });

  it("lists the saved explanations in the rail, with when their numbers are from", async () => {
    renderReports({ inHub: true });
    const section = await screen.findByTestId("why-rail-section");
    expect(
      within(section).getByRole("heading", { name: "Change explanations" }),
    ).toBeInTheDocument();
    const rows = within(section).getAllByTestId("why-rail-row");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("Why did error rate change?");
    // The date alone; "Numbers as of" is in its tooltip.
    const asOf = within(rows[0]).getByTestId("why-rail-as-of");
    expect(asOf).toHaveTextContent(/^Dec 2, 00:00 UTC$/);
    // The tooltip describes the date; it does not rename it in the link.
    expect(asOf).not.toHaveAttribute("aria-label");
    fireEvent.mouseOver(asOf);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Still true · Numbers as of Dec 2, 00:00 UTC",
    );
    expect(within(rows[0]).getByTestId("why-rail-window")).toHaveTextContent(
      /^Nov 18 – Dec 1$/,
    );
    expect(rows[0]).toHaveAttribute(
      "href",
      `/dashboard/insights/${PROJECT}/reports/why/e1`,
    );
    expect(rows[1]).toHaveTextContent("Running");
    expect(within(rows[1]).queryByTestId("why-rail-as-of")).toBeNull();
    // The name starts with the visible text, so "click Open list" finds it.
    const openList = within(section).getByRole("link", {
      name: "Open list of change explanations",
    });
    expect(openList).toHaveTextContent(/^Open list$/);
    expect(openList).toHaveAttribute(
      "href",
      `/dashboard/insights/${PROJECT}/reports/why`,
    );
    expect(whyReads()[0][1]).toMatchObject({
      params: { project_id: PROJECT },
    });
  });

  it("labels a recovered change the way the list does", async () => {
    vi.mocked(axios.get).mockImplementation(() =>
      ok({
        explanations: [
          {
            ...SAVED[0],
            truth_status: "recovered",
            recovered_at: "2026-12-03T05:00:00+00:00",
          },
        ],
      }),
    );
    renderReports({ inHub: true });
    const [saved] = await screen.findAllByTestId("why-rail-row");
    expect(within(saved).getByTestId("why-rail-recovered")).toHaveTextContent(
      "Recovered on Dec 3",
    );
  });

  it("shows no rail section while the project has no explanations", async () => {
    let answered;
    vi.mocked(axios.get).mockImplementation(() => {
      answered = ok({ explanations: [] });
      return answered;
    });
    renderReports({ inHub: true });
    await screen.findByText("Start from a template");
    await waitFor(() => expect(whyReads().length).toBeGreaterThan(0));
    await act(async () => {
      await answered;
    });
    expect(screen.queryByTestId("why-rail-section")).toBeNull();
    // The template still leads to the list, where the empty state is.
    expect(screen.getAllByTestId("why-template")).toHaveLength(2);
  });
});

describe("New report's template link", () => {
  const renderOption = (props) =>
    render(
      <ThemeProvider
        theme={createTheme({ palette: palette("light"), typography })}
      >
        <MemoryRouter>
          <InsightsHubContext.Provider
            value={{ inHub: true, projectId: PROJECT, setProject() {} }}
          >
            <WhyTemplateOption {...props} />
          </InsightsHubContext.Provider>
        </MemoryRouter>
      </ThemeProvider>,
    );

  it("is disabled while the report is starting", () => {
    renderOption({ disabled: true });
    expect(screen.getByTestId("why-template")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("is enabled otherwise", () => {
    renderOption({});
    expect(screen.getByTestId("why-template")).not.toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("is disabled in New report while a report is starting", async () => {
    // The scope has rows to read, and the start never answers, so New
    // report stays busy.
    mocks.post.mockImplementation((url) =>
      url === "/tracer/insights/estimate/"
        ? ok({
            population: 108,
            population_is_lower_bound: false,
            sample_size: 108,
          })
        : new Promise(() => {}),
    );
    renderReports({ inHub: true });
    await screen.findByText("Start from a template");
    // The rail's row is outside New report, and is not disabled by it.
    const option = () => {
      const templates = screen.getAllByTestId("why-template");
      return templates.find((template) => !template.closest("nav"));
    };
    const run = await screen.findByRole("button", { name: "Run report" });
    await waitFor(() => expect(run).toBeEnabled());
    expect(option()).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(run);
    await waitFor(() =>
      expect(option()).toHaveAttribute("aria-disabled", "true"),
    );
    expect(
      mocks.post.mock.calls.filter(([url]) => url === "/tracer/insights/runs/"),
    ).toHaveLength(1);
  });
});

describe("With the flag off, or outside the hub", () => {
  it.each([
    ["in the hub with the flag off", { inHub: true, flag: false }],
    ["in Observe with the flag on", { inHub: false, flag: true }],
  ])(
    "shows no template, no rail section and reads nothing %s",
    async (_label, { inHub, flag }) => {
      setWhyExplainerOverride(flag);
      renderReports({ inHub });
      await screen.findByRole("radiogroup", { name: "What to learn" });
      expect(
        await screen.findByText("Start from a template"),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("why-template")).toBeNull();
      expect(screen.queryByText("Why did a number change?")).toBeNull();
      expect(screen.queryByTestId("why-rail-section")).toBeNull();
      expect(whyReads()).toHaveLength(0);
    },
  );
});
