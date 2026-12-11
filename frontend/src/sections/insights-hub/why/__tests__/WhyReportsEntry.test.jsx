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
import userEvent from "@testing-library/user-event";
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
import {
  WhyRailSection,
  WhyTemplateOption,
  WhyTemplateRow,
} from "../WhyReportsEntry";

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
    created_at: "2026-12-01T23:50:00+00:00",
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
    // Held, so a truth chip shown beside the run state would be caught.
    truth_status: "still_true",
    recovered_at: null,
    snapshot_at: null,
    created_at: "2026-12-06T09:15:00+00:00",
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

  it("lists the saved explanations in the rail, with when each was saved", async () => {
    renderReports({ inHub: true });
    const section = await screen.findByTestId("why-rail-section");
    expect(
      within(section).getByRole("heading", { name: "Change explanations" }),
    ).toBeInTheDocument();
    const rows = within(section).getAllByTestId("why-rail-row");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("Why did error rate change?");
    // The saved time alone; "Numbers as of" is in its tooltip.
    const saved = within(rows[0]).getByTestId("why-rail-saved");
    expect(saved).toHaveTextContent(/^Dec 1, 23:50 UTC$/);
    // The tooltip describes the link; it does not rename it.
    expect(rows[0]).not.toHaveAttribute("aria-label");
    fireEvent.mouseOver(saved);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Saved Dec 1, 23:50 UTC · Numbers as of Dec 2, 00:00 UTC",
    );
    expect(within(rows[0]).getByTestId("why-rail-window")).toHaveTextContent(
      /^Nov 18 – Dec 1$/,
    );
    expect(rows[0]).toHaveAttribute(
      "href",
      `/dashboard/insights/${PROJECT}/reports/why/e1`,
    );
    // A run still working shows its state and saved time, no "Still true".
    expect(rows[1]).toHaveTextContent("Running");
    expect(within(rows[1]).getByTestId("why-rail-saved")).toHaveTextContent(
      /^Dec 6, 09:15 UTC$/,
    );
    expect(within(rows[1]).queryByTestId("why-rail-still-true")).toBeNull();
    expect(within(rows[1]).queryByTestId("why-rail-recovered")).toBeNull();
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

  it("marks a change that has held as Still true", async () => {
    renderReports({ inHub: true });
    const [held] = await screen.findAllByTestId("why-rail-row");
    expect(within(held).getByTestId("why-rail-still-true")).toHaveTextContent(
      /^Still true$/,
    );
    expect(within(held).queryByTestId("why-rail-recovered")).toBeNull();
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
    expect(within(saved).queryByTestId("why-rail-still-true")).toBeNull();
  });

  it("shows when the numbers are from when the saved time is missing", async () => {
    vi.mocked(axios.get).mockImplementation(() =>
      ok({ explanations: [{ ...SAVED[0], created_at: null }] }),
    );
    renderReports({ inHub: true });
    const [row] = await screen.findAllByTestId("why-rail-row");
    const date = within(row).getByTestId("why-rail-saved");
    expect(date).toHaveTextContent(/^Dec 2, 00:00 UTC$/);
    fireEvent.mouseOver(date);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Numbers as of Dec 2, 00:00 UTC$/,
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

describe("The rail's template row", () => {
  it("says what the list holds in its tooltip, keeping its name", async () => {
    render(
      <ThemeProvider
        theme={createTheme({ palette: palette("light"), typography })}
      >
        <MemoryRouter>
          <InsightsHubContext.Provider
            value={{ inHub: true, projectId: PROJECT, setProject() {} }}
          >
            <WhyTemplateRow />
          </InsightsHubContext.Provider>
        </MemoryRouter>
      </ThemeProvider>,
    );
    const row = screen.getByRole("link", { name: "Why did a number change?" });
    expect(row).toHaveAttribute(
      "href",
      `/dashboard/insights/${PROJECT}/reports/why`,
    );
    fireEvent.mouseOver(row);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "What changed this week: each number that moved, what led to it and how sure we are",
    );
  });
});

describe("The rail's saved explanations, by keyboard", () => {
  it("shows when each was saved on focus, keeping the link's name", async () => {
    const user = userEvent.setup();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider
          theme={createTheme({ palette: palette("light"), typography })}
        >
          <MemoryRouter>
            <InsightsHubContext.Provider
              value={{ inHub: true, projectId: PROJECT, setProject() {} }}
            >
              <WhyRailSection />
            </InsightsHubContext.Provider>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    const rows = await screen.findAllByTestId("why-rail-row");
    await user.tab();
    expect(
      screen.getByRole("link", { name: "Open list of change explanations" }),
    ).toHaveFocus();
    await user.tab();
    expect(rows[0]).toHaveFocus();
    // No mouse: focus alone shows both times.
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Saved Dec 1, 23:50 UTC · Numbers as of Dec 2, 00:00 UTC",
    );
    expect(rows[0]).toHaveAccessibleDescription(
      "Saved Dec 1, 23:50 UTC · Numbers as of Dec 2, 00:00 UTC",
    );
    expect(rows[0]).toHaveAccessibleName(/^Why did error rate change\?/);
    expect(rows[0]).not.toHaveAccessibleName(/Saved|Numbers as of/);
    // One tab stop per row.
    await user.tab();
    expect(rows[1]).toHaveFocus();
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
